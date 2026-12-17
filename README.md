# claude-assistant

Docker-харнесс для Claude-ассистента разработки с **полноценным диалогом в Slack**, доступом к исходникам проекта,
поиском в логах Splunk Enterprise, созданием GitHub issues, Linux-инструментами/cron и долговременной памятью.

```
Slack (Socket Mode, DM / @mention / треды)
        │
        ▼
┌─────────────────────────────────────────────────────────────┐
│  контейнер claude-assistant                                 │
│                                                             │
│  supervisord (root)                                         │
│   ├─ slack-bot (user claude)                                │
│   │    Slack Bolt AsyncApp → Claude Agent SDK (OAuth)       │
│   │    сессии по тредам → SQLite (/data/state)              │
│   │    стриминг ответов в Slack                             │
│   └─ cron (root) → задачи пользователя claude               │
│                     └─ /usr/local/bin/claude-ask → Claude   │
│                                                             │
│  MCP stdio-серверы (общий config/mcp.json → .mcp.json):     │
│   • «splunk»: splunk_search → Splunk Enterprise REST API    │
│   • «ops»: slack_post_message / slack_list_channels,        │
│            github_create_issue, memory_*                    │
│                                                             │
│  Claude Code CLI + Bash/Read/Write/Edit/Grep/Glob           │
│   /workspace/project — исходники проекта (ro)               │
│   /workspace/work    — скрипты, артефакты, логи cron        │
└─────────────────────────────────────────────────────────────┘
```

## Что умеет

- **Полноценный диалог в Slack:** личные сообщения боту, упоминания в каналах, продолжение в тредах без повторного
  упоминания. Ответы приходят в тред, контекст треда сохраняется между сообщениями и перезапусками контейнера
  (сессия Claude Agent SDK хранится в SQLite). Пока Claude работает, сообщение-заглушка обновляется статусом
  (какой инструмент используется / частичный текст); длинные ответы разбиваются на несколько сообщений.
  Команды `!new` (сбросить контекст треда) и `!help`.
- **Исходники проекта:** `PROJECT_PATH` монтируется в `/workspace/project` только для чтения (по умолчанию; можно
  переключить на `:rw` в `docker-compose.yml`). Claude читает код через `Read`/`Grep`/`Glob`/`Bash`.
- **Splunk Enterprise:** MCP-сервер `splunk` (инструмент `splunk_search`) ходит в REST API (`/services/search/jobs`) с bearer-токеном
  (или basic auth), поддерживает `earliest`/`latest`/`max_results`, таймауты и `SPLUNK_VERIFY_SSL=false` для
  самоподписанных сертификатов. Опасные команды (`delete`, `outputlookup`, `collect`, `script`, …) блокируются.
- **GitHub:** `github_create_issue` создаёт issue в репозитории по умолчанию (`GITHUB_DEFAULT_REPO`) или в явно
  указанном `owner/repo`, с labels/assignees.
- **Slack из агента:** `slack_post_message` / `slack_list_channels` для проактивных сообщений, отчётов и cron-задач;
  опциональный allowlist каналов (`SLACK_ALLOWED_CHANNELS`).
- **Linux и cron:** в контейнере есть `bash`, `git`, `curl`, `jq`, `python3`, `ripgrep`, `crontab` и демон `cron`;
  агент может писать скрипты в `/workspace/work/scripts/` и создавать cron-задачи, которые сохраняются в томе.
- **Память:** заметки в markdown-файлах в `/data/memory` через MCP-инструменты `memory_save_note`,
  `memory_search_notes`, `memory_read_note`, `memory_list_notes`, `memory_delete_note`.
- **OAuth Claude:** используется `CLAUDE_CODE_OAUTH_TOKEN` из `claude setup-token` (подписка Pro/Max/Ultra/Team/Enterprise)
  либо интерактивный `/login` с сохранением credentials в томе `claude-home`.

## Быстрый старт

Требования: Docker + Docker Compose v2, подписка Claude с доступом к Claude Code, Slack-приложение, доступ к Splunk
Enterprise REST API, GitHub PAT.

### 1. Заполнить `.env`

```bash
cp .env.example .env
chmod 600 .env
$EDITOR .env
```

Обязательные параметры: `CLAUDE_CODE_OAUTH_TOKEN`, `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `SLACK_DEFAULT_CHANNEL`,
`SPLUNK_URL`, `SPLUNK_TOKEN` (или `SPLUNK_USERNAME`+`SPLUNK_PASSWORD`), `GITHUB_TOKEN`, `GITHUB_DEFAULT_REPO`,
`PROJECT_PATH` (абсолютный путь к проекту на хосте). Подробности по каждому — ниже.

### 2. OAuth-токен Claude

Рекомендуемый вариант для headless-бота — долгоживущий токен (действует около года):

```bash
# на машине, где установлен Claude Code и выполнен вход в подписку:
claude setup-token
```

Команда откроет браузерную авторизацию и напечатает токен. Скопируйте его в `.env` как
`CLAUDE_CODE_OAUTH_TOKEN=...`.

Можно сгенерировать токен и внутри контейнера (одноразовая команда автоматически выполняется от пользователя
`claude` и использует тот же том `claude-home`):

```bash
docker compose run --rm claude-assistant claude setup-token
```

Альтернатива без переменной в `.env`: один раз войти интерактивно — выполнить
`docker compose run --rm claude-assistant claude`, затем `/login` в сессии. Credentials сохранятся в томе
`claude-home` (`/home/claude/.claude`), и бот сможет ими пользоваться. Для cron-задач всё равно удобнее
`CLAUDE_CODE_OAUTH_TOKEN` (см. раздел про cron).

### 3. Slack-приложение (Socket Mode)

Нужно создать Slack-приложение с ботом и Socket Mode (публичный URL/webhook не требуется — контейнер сам
подключается к Slack по исходящему WebSocket).

1. Откройте <https://api.slack.com/apps> → **Create New App** → **From an app manifest**, выберите workspace и
   вставьте содержимое [`examples/slack-app-manifest.yaml`](examples/slack-app-manifest.yaml).
2. **Basic Information → App-Level Tokens → Generate Token and Scopes**: добавьте scope `connections:write`,
   скопируйте токен `xapp-...` в `.env` → `SLACK_APP_TOKEN`.
3. **Install App** → установите приложение в workspace; скопируйте **Bot User OAuth Token** (`xoxb-...`) в
   `.env` → `SLACK_BOT_TOKEN`.
4. Пригласите бота в нужные каналы: `/invite @Claude Assistant`. Для личного диалога просто напишите боту в
   Direct Messages.
5. Если меняете scopes/events вручную, минимальный набор:
   - Bot scopes: `app_mentions:read`, `channels:history`, `channels:read`, `chat:write`, `groups:history`,
     `groups:read`, `im:history`, `im:read`, `im:write`, `users:read`.
   - Bot events: `app_mention`, `message.channels`, `message.groups`, `message.im`.
   - Socket Mode: включён.

### 4. Splunk Enterprise

- `SPLUNK_URL` — адрес management-port, обычно `https://<splunk-host>:8089` (без `/services/...`).
- Создайте токен в Splunk: **Settings → Tokens** (нужны права на поиск в нужных индексах) либо укажите
  `SPLUNK_USERNAME`/`SPLUNK_PASSWORD` для basic auth.
- Для самоподписанного сертификата поставьте `SPLUNK_VERIFY_SSL=false` (только в доверенной сети).
- По умолчанию инструмент ждёт завершения поиска `SPLUNK_TIMEOUT` секунд (120).
- Альтернатива: официальный **Splunk MCP Server** (Splunkbase app #7931) можно подключить в `.mcp.json` вместо
  встроенного `splunk_search`, если он установлен в вашем Splunk; встроенный инструмент работает с любым
  Splunk Enterprise по REST API без установки приложений.

### 5. GitHub

Создайте fine-grained PAT (Settings → Developer settings → Fine-grained tokens) с доступом к нужному
репозиторию и правами **Issues: Read and write**, **Metadata: Read**; положите в `.env` как `GITHUB_TOKEN`,
репозиторий — `GITHUB_DEFAULT_REPO=owner/repo`. Для GitHub Enterprise Server можно задать `GITHUB_API_URL`.

### 6. Запуск

```bash
docker compose up -d --build
docker compose ps
docker compose logs -f --tail=100
```

Проверка:

```bash
make health   # supervisorctl: slack-bot и cron в RUNNING
```

Напишите боту в личку или упомяните в канале (`@Claude Assistant привет`). Ответ появится в треде.

## Использование

### В Slack

- **DM боту** — один непрерывный диалог в личке: каждое следующее сообщение продолжает контекст, ответы приходят
  прямо в чат (если вы ответили в треде — бот ответит в этом треде). Начать заново — командой `!new`.
- **Канал:** упомяните бота — он ответит в треде под вашим сообщением; дальнейшие сообщения в этом треде можно
  писать без упоминания. Обычные сообщения в каналах без упоминания и без существующего диалога игнорируются.
- **`!new`** (или `!reset` / `!clear`)** — сбросить контекст (в личке — весь диалог; в канале — сессию ветки).
- **`!help`** — краткая справка.

Примеры задач:

- «Посмотри в исходниках, как обрабатывается retry в сервисе X, и объясни».
- «Проверь в Splunk ошибки за последний час по сервису Y и сделай сводку».
- «Оформи найденную проблему как GitHub issue в нашем репозитории».
- «Напиши скрипт для проверки дисков и поставь его в cron на каждый день в 9 утра».
- «Запомни, что релизные окна у нас по вторникам, и учитывай это дальше».

### CLI и одноразовые запросы

```bash
make shell                      # bash в контейнере от пользователя claude
make agent                      # интерактивный Claude Code в /workspace
make ask PROMPT="Сделай краткий обзор структуры проекта"
make logs
make restart
make down                       # тома с памятью/сессиями/cron/home сохраняются
```

Вручную (обратите внимание на `-u claude` — контейнерный supervisor запущен от root только для cron):

```bash
docker compose exec -u claude claude
docker compose exec -T -u claude claude -p "Сколько файлов в проекте?"
docker compose exec -u claude bash
```

`docker compose run --rm claude-assistant <команда>` автоматически выполняет команду от пользователя `claude`.

### Cron-задачи

Демон `cron` запущен в контейнере под root и выполняет crontab пользователя `claude`; сами задачи запускаются
от пользователя `claude` с `HOME=/home/claude`. Файлы crontab хранятся в томе `claude-cron`.

Важно: **cron не наследует переменные окружения контейнера**. Обёртка `/usr/local/bin/claude-ask` загружает
сохранённые переменные из `/home/claude/.assistant/env` (entrypoint записывает туда OAuth-токен, Slack/Splunk/GitHub
настройки) и переходит в `/workspace`. Используйте её в cron-задачах:

```cron
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin
TZ=Europe/Moscow

0 9 * * * /usr/local/bin/claude-ask "Проверь в Splunk ошибки за последние 24 часа и пришли краткий отчёт в Slack через slack_post_message." >> /workspace/work/logs/cron.log 2>&1
```

Готовый пример: [`examples/crontab.example`](examples/crontab.example) и
[`examples/cron/splunk-errors-report.sh`](examples/cron/splunk-errors-report.sh).

```bash
# посмотреть / установить пример (внутри контейнера как claude)
docker compose exec -u claude crontab -l
docker compose exec -u claude bash -c 'cp /workspace/work/...'
# агент также умеет сам создавать задачи через crontab; см. config/CLAUDE.md
tail -f ...  # логи: /workspace/work/logs/cron.log внутри контейнера или том claude-work
```

Проверить, что задача переживает перезапуск: `docker compose restart`, затем
`docker compose exec -u claude crontab -l`.

### Память

Заметки — обычные markdown-файлы в томе `claude-memory` (`/data/memory` внутри контейнера). Их можно смотреть
и бэкапить:

```bash
docker compose exec -u claude ls -la /data/memory
docker run --rm -v claude-assistant_claude-memory:/data -v "$PWD:/backup" alpine \
  tar czf /backup/memory-backup.tgz -C /data .
```

## MCP-серверы (`splunk` и `ops`)

Оба stdio MCP-сервера реализованы одним модулем `assistant/mcp_server.py` (`--profile ops|splunk`) и описаны в
**одном** файле `config/mcp.json`, который bind-mount'ится в `/workspace/.mcp.json`:

- Slack-бот (Claude Agent SDK) получает путь к этому файлу (`MCP_CONFIG_PATH`, по умолчанию `/workspace/.mcp.json`)
  при каждом запросе; используется `strict_mcp_config=True`.
- Claude Code CLI и cron читают тот же `/workspace/.mcp.json` как project-scope MCP-конфиг.

Инструменты:

| Сервер | Инструмент | Назначение |
|---|---|---|
| `splunk` | `splunk_search(query, earliest="-24h", latest="now", max_results=20)` | Поиск в Splunk Enterprise (SPL, read-only guardrails) |
| `ops` | `slack_post_message(text, channel?, thread_ts?)` | Сообщение в Slack-канал/тред (канал по умолчанию — `SLACK_DEFAULT_CHANNEL`) |
| `ops` | `slack_list_channels(limit=200)` | Список публичных/приватных каналов, доступных боту |
| `ops` | `github_create_issue(title, body="", repo?, labels?, assignees?)` | Создать GitHub issue |
| `ops` | `memory_save_note(title, content, tags?, id?)` | Сохранить/обновить заметку |
| `ops` | `memory_search_notes(query, limit=10)` | Поиск по заметкам |
| `ops` | `memory_read_note(id)` | Прочитать заметку |
| `ops` | `memory_list_notes(limit=50, tag?)` | Список заметок |
| `ops` | `memory_delete_note(id)` | Удалить заметку |

### Добавить свой MCP-сервер

Достаточно отредактировать `config/mcp.json` на хосте (файл примонтирован в контейнер; пересобирать образ не нужно,
изменения подхватываются на следующем запросе к боту / запуске CLI или cron):

```json
{
  "mcpServers": {
    "ops":    { "type": "stdio", "command": "/usr/local/bin/ops-mcp", "args": [] },
    "splunk": { "type": "stdio", "command": "/usr/local/bin/splunk-mcp", "args": [] },
    "my-mcp": {
      "type": "stdio",
      "command": "/opt/venv/bin/python",
      "args": ["/opt/assistant/my_mcp.py"],
      "env": { "MY_TOKEN": "${MY_TOKEN}" }
    },
    "remote-mcp": {
      "type": "http",
      "url": "https://mcp.example.internal/mcp",
      "headers": { "Authorization": "Bearer ${REMOTE_TOKEN}" }
    }
  }
}
```

Секреты кладите в `.env` (переменные окружения контейнера); stdio-серверы получают окружение контейнера плюс
`env` из конфига. После правки проверьте: `docker compose exec -u claude claude mcp list` (должны быть `ops`,
`splunk` и ваши серверы в статусе `✔ Connected`) и `make smoke`. Официальные/community MCP-серверы (GitHub
`github/github-mcp-server`, Knowledge Graph Memory, Slack plugin) подключаются туда же по стандартному формату.

## Переменные окружения

| Переменная | Описание |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | Долгоживущий OAuth-токен Claude (`claude setup-token`) |
| `ANTHROPIC_MODEL` | Необязательная модель (по умолчанию — выбор CLI) |
| `SLACK_BOT_TOKEN` | Bot token `xoxb-...` |
| `SLACK_APP_TOKEN` | App-level token `xapp-...` со scope `connections:write` (Socket Mode) |
| `SLACK_DEFAULT_CHANNEL` | Канал для `slack_post_message`, если `channel` не указан (`#alerts` или ID) |
| `SLACK_ALLOWED_CHANNELS` | Необязательный allowlist каналов через запятую (имена или ID) |
| `SPLUNK_URL` | URL Splunk Enterprise REST API, обычно `https://host:8089` |
| `SPLUNK_TOKEN` | Bearer-токен Splunk (или `SPLUNK_USERNAME` + `SPLUNK_PASSWORD`) |
| `SPLUNK_VERIFY_SSL` | `true`/`false`, проверка TLS-сертификата Splunk |
| `SPLUNK_TIMEOUT` | Максимальное ожидание поиска, секунды (по умолчанию 120) |
| `GITHUB_TOKEN` | PAT для GitHub issues |
| `GITHUB_DEFAULT_REPO` | Репозиторий по умолчанию `owner/repo` |
| `PROJECT_PATH` | Путь к исходникам на хосте (монтируется в `/workspace/project`) |
| `TZ` | Часовой пояс (cron и бот), например `Europe/Moscow` |
| `USER_UID`, `USER_GID` | UID/GID пользователя `claude` (по умолчанию 1000) |

Секреты хранятся только в `.env` (не коммитится) и передаются в контейнер через `env_file`. Внутри контейнера
entrypoint делает снимок нужных переменных в `/home/claude/.assistant/env` (права 600, владелец `claude`) для
cron-обёртки и отмечает `/workspace` как доверенный в `/home/claude/.claude.json`, чтобы project-настройки Claude
Code (permissions, `.mcp.json`, `CLAUDE.md`) применялись без интерактивного вопроса о доверии.

## Тома

| Том | В контейнере | Что хранит |
|---|---|---|
| bind `./config/mcp.json` | `/workspace/.mcp.json` | Единый MCP-конфиг для Slack-бота, CLI и cron (`:ro`) |
| bind `${PROJECT_PATH}` | `/workspace/project` | Исходники проекта (по умолчанию `:ro`) |
| `claude-memory` | `/data/memory` | Markdown-заметки памяти |
| `claude-state` | `/data/state` | SQLite `sessions.db` (связь тредов Slack ↔ сессии Claude) |
| `claude-work` | `/workspace/work` | Скрипты, артефакты, логи cron и вывод |
| `claude-home` | `/home/claude` | Настройки/сессии/credentials Claude, `.assistant/env` |
| `claude-cron` | `/var/spool/cron/crontabs` | Crontab пользователя `claude` |

## Безопасность

- Агент (Slack-бот и cron-задачи) работает от непривилегированного пользователя `claude`; root используется только
  для `supervisord`/`cron`/инициализации томов в entrypoint.
- Исходники монтируются read-only по умолчанию; host Docker socket и SSH-ключи не монтируются.
- Используйте минимальные права токенов: Slack bot scopes из манифеста, Splunk-токен с доступом только к нужным
  индексам, GitHub fine-grained PAT только на Issues/Metadata нужного репозитория.
- Задайте `SLACK_ALLOWED_CHANNELS`, если агент должен писать только в определённые каналы.
- Splunk-инструмент блокирует мутирующие SPL-команды; но помните, что агент может выполнять произвольные
  read-only запросы — ограничивайте права токена на стороне Splunk.
- Не передавайте в чат секреты; `CLAUDE.md` инструктирует агента не выводить токены и не делать разрушительных
  действий без запроса.

## Разработка и тесты

```bash
# на хосте (без внешних зависимостей; используются stdlib и fake-объекты):
PYTHONPATH=. python3 -m unittest discover -s tests -v

# внутри собранного образа:
make test
make smoke
```

Структура проекта:

```
Dockerfile, docker-compose.yml, supervisord.conf, entrypoint.sh
bin/            ops-mcp, splunk-mcp, slack-bot, claude-ask, healthcheck
config/         CLAUDE.md, settings.json, mcp.json (единый MCP-конфиг)
assistant/      модули: slack_bot, claude_runner, mcp_server, splunk, github_api,
                slack_api, memory, sessions, slack_format, config, errors
examples/       slack-app-manifest.yaml, crontab.example, cron/*.sh
scripts/        smoke-test.sh
tests/          unit-тесты (unittest)
```

## Диагностика

- `docker compose logs -f` — логи `supervisord`, `cron`, `slack-bot`.
- `docker compose exec claude-assistant /usr/local/bin/healthcheck` — статус процессов.
- Бот не отвечает в Slack: проверьте `SLACK_BOT_TOKEN`/`SLACK_APP_TOKEN`, что Socket Mode включён, приложение
  установлено, бот приглашён в канал (DM работает без приглашения), логи `slack-bot` на ошибки Slack API.
- Ошибка авторизации Claude: токен `CLAUDE_CODE_OAUTH_TOKEN` мог истечь или не относится к подписке; обновите
  `claude setup-token` или войдите через `docker compose run --rm claude-assistant claude` → `/login`.
- Splunk 403/SSL/timeout: проверьте `SPLUNK_URL` (порт 8089, без `/services`), права токена, `SPLUNK_VERIFY_SSL`,
  увеличьте `SPLUNK_TIMEOUT`.
- Память/задачи не сохраняются после пересоздания: проверьте, что используются именованные тома из
  `docker-compose.yml` (`docker volume ls | grep claude-assistant`), а не `down -v`.
- Cron-задача не срабатывает: в crontab должен быть `PATH=/usr/local/bin:/usr/bin:/bin`, команда —
  `/usr/local/bin/claude-ask ...`, логи — в `/workspace/work/logs/cron.log`; проверьте `crontab -l` от
  пользователя `claude`.
