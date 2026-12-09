# Архитектура gdi 0.4: автономный агент и host CI

Реализованы Git protocol v3 и CI protocol v1/v2. Обычный обмен работает без worker;
автономный CI требует один раз настроенного host. Python 3.10.12, стандартная
библиотека, внешние Git/rclone; для GitHub Actions — act/Docker. Человеческий workflow: [QUICKSTART.md](../user/QUICKSTART.md),
инструкция агенту с Drive-коннектором: [docs/user/agent.md](../user/agent.md),
CI через обычный CLI с rclone: [docs/user/ci.md](../user/ci.md).

## Поток данных

```mermaid
flowchart LR
    A[Агент: исходники и commits] --> C[gdi client]
    C <--> D[Drive: bundles и CI jobs]
    D <--> W[Постоянный worker пользователя]
    W --> K[Проверенный Git cache]
    K --> X[Отдельный checkout точного SHA]
    X --> P[act: GitHub Actions workflows из commit]
    P --> S[Durable spool: консоль и result]
    S --> D
    C --> A
```

Агент отправляет один или несколько commits, worker проверяет выбранный HEAD,
агент видит этапы/heartbeat и stdout+stderr, получает проверенный FAIL/PASS,
исправляет код новым commit и повторяет цикл. Рабочий каталог пользователя не
меняется; получение проверенной версии — отдельный `pull --passed --job`.

## Компоненты

| Модуль | Ответственность |
| --- | --- |
| `repository.py` | Локальный `init`, исключение `.gdi`, проверенный online clone со сборкой во временном каталоге |
| `publication.py` | Общее transport-independent ядро подготовки/проверки Git publications |
| `work.py` | Git work binding, нумерованные части и пустой import marker, без сетевого I/O |
| `agent_work.py` | Offline snapshot adapter команд `agent work`, без rclone |
| `work_lifecycle.py` | Opt-in repository capability, confirmed import order, retirement schemas/archives и защита stale refs |
| `work_gc.py` | Work retention и удаление папок, использует общий GC verifier/dependency plan |
| `work_import.py` | Операторские pinned squash plans, pending journal, завершение marker delivery через Exchange |
| `exchange.py`, `cache.py`, `git.py` | Git metadata chains, full/delta bundles, quarantine, cache, fast-forward |
| `transport.py` | rclone: immutable artifacts, ограниченные mutable snapshots, scoped deletion |
| `ci_protocol.py` | CI request/result schemas, identities, canonical JSON, checksums, durable writes |
| `ci.py` | Durable outbox, submit/cancel/retry, progress/logs, verified results, защита от позднего PASS и pull gate |
| `agent_ci.py` | Подготовка/проверка CI и отмены из снимков коннектора без rclone |
| `worker_config.py` | Общие настройки host/root/таймаутов/runner, вычисление revision |
| `local_config.py` | Собственные `.gdi/config.json` и чтение legacy Git sections |
| `inbox.py` | Общие immutable уведомления, checksum и строгая маршрутизация |
| `workflow.py` | Запуск act, проверка завершения jobs и сбор artifact store |
| `runner.py` | Фактическое окружение/revision, ownership и cleanup Docker containers |
| `ledger.py` | SQLite WAL/FULL: разделение исполнения и доставки результата |
| `worker.py` | Queue discovery, claims, recovery, source restoration, publisher, persistent loop |
| `executor.py` | Binary console capture, stages, process groups, timeouts, Linux process identity |
| `service.py` | Явная установка/управление systemd user service |
| `gc.py` | Проверяемый bundle GC и отказ при незавершённых CI jobs |
| `cli.py` | CLI, JSON stdout и progress stderr |

## Идентичность и конкуренция

Каждый job связывает `repository_id`, `ref`, `head`, `publication_id`, `worker_id`,
`profile_id`, `profile_revision`, `job_id`. Request не содержит shell-команд или
host paths. Request v2 закрепляет selector workflows из commit.
Config worker version 2 задаёт общие параметры host и не содержит список проектов.
Revision — SHA256 общих параметров и фактического act/Docker/base image окружения. Секреты
рекомендуется передавать через унаследованное окружение, вне profile config.

Push использует существующую последовательную модель одного writer на ref с
обнаружением конфликтующих продолжений metadata chain. CI: один назначенный worker
на request, одно исполнение одновременно в процессе worker. Несколько host общего
root имеют разные worker_id; клиент выбирает исполнителя явно либо по свежим
capabilities/heartbeat, окружению и нагрузке. Локальный flock
не допускает два экземпляра с одним worker ID/state directory на одном host.
Immutable claim не является распределённой блокировкой; exactly-once не заявляется.
Supervisor сохраняет отмену, цепочку попыток и immutable successor до новой inbox;
конфликты независимых coordinators вызывают отказ. Политики, агентские snapshots
и границы координации: [docs/admin/scheduling.md](../admin/scheduling.md).
Read/write доступ к папке Drive означает доверие участнику;
SHA256 проверяет целостность, не авторство.

## CLI и принятие результата

```bash
gdi push drive --ci --worker user-host --profile full --json
gdi ci submit drive --publication PUBLICATION_ID --worker user-host --profile full --json
gdi ci status drive JOB_ID --json
gdi ci wait drive JOB_ID --follow --timeout 3600 --json
gdi ci logs drive JOB_ID --follow
gdi ci logs drive JOB_ID --output ./ci.log
gdi ci cancel drive JOB_ID --json
gdi ci retry drive JOB_ID --json
gdi ci retry drive JOB_ID --worker OTHER_WORKER_ID --json
gdi pull drive --passed --job JOB_ID --profile full
```

Push создаёт job по возвращённым значениям публикации, не перечитывает HEAD.
Submit закрепляет revision из capabilities. Outbox сохраняет request до upload;
повтор той же публикации/worker/profile/revision переиспользует job. Retry по
проверенному terminal result или доставленной поддерживаемой отмене создаёт новый
ID, ссылается на прежний и использует revision выбранного worker. Publication,
profile, workflow selector и GitHub namespace исходной попытки сохраняются.
Дедупликация действует при сохранённом локальном outbox.

`status` может показывать advisory state, но добавляет `verified: false` до принятия
результата. Клиент принимает terminal result после проверки исходного request, всех
identity fields, полного log и всех объявленных artifacts по bytes/SHA256,
final status, SHA256 пакета и полного binary log.
`PASS` также требует успешные blocking stage results.

Отмена хранится в immutable cancel.json, привязанном к bytes исходного request,
и требует `cancel_version:1` worker. CANCEL_REQUESTED означает доставку marker;
проверенный CANCELLED — подтверждённую остановку собственного исполнения.
Worker и читатель сохраняют проверенную отмену локально. Поздний обычный result
отменённого job не становится действующим PASS даже при загрузке, уже начавшейся
до отмены. Если результат уже сохранён локально, исходные immutable файлы остаются
историей, полный CANCELLED публикуется отдельным комплектом в `cancelled/`.
Восстановление продолжает доставку и подтверждение inbox без повторного CI.
Схемы и исключение для legacy withdrawal: [docs/development/ci-protocol.md](ci-protocol.md).

`wait`: PASS → 0, другой terminal/ошибка gdi → 1, аргументы → 2, timeout ожидания → 124,
Ctrl+C → 130. JSON ошибки содержит `kind: GDI_ERROR`, а terminal outcome — `state`.
Ожидание и просмотр логов не отменяют задания. JSON stdout содержит один итоговый
объект, progress/console wait идут в stderr. Status/logs имеют exit 0 при успешном чтении.

`pull --passed` требует явные job/profile, совпадение ветки и проверенный PASS.
Восстанавливает историю, импортирует выбранный SHA и применяет только fast-forward
к **SHA результата**; новый непроверенный tip не подменяет его. Требует чистый
worktree и повторно проверяет branch/HEAD/status перед применением.

## Протокол Drive

```text
<root>/
    inbox/<event-id>-<sha256>.json
    ci/workers/<worker-id>/capabilities.json
    ci/workers/<worker-id>/status.json
    <project>/
        repository.json
        bundles/<sha256>.bundle
        branches/<encoded-branch>/<publication>.json
        ci/jobs/<job-id>/
            submission.json, worker.running.json
            status.json
            result-<sha256>.zip
            cancelled/result-<sha256>.zip  # при поздней отмене
```

Вход: durable local outbox → один самодостаточный inbox-файл → read-back proof.
Файл содержит полный request и repository_path; job ID и SHA256 связывают все bytes.
Worker архивирует submission.json до исполнения. Worker в простое
опрашивает только общую inbox, без обхода проектов и архива jobs. Пустая, частичная
или неверная запись остаётся для retry и не мешает другим заданиям. Разные producers
создают разные immutable файлы, общего изменяемого индекса нет.
Обычный push публикует notification без автоматического CI и изменения рабочих веток.

Ledger сохраняет request, маршрут проекта и имя уведомления. Выход: durable result →
durable artifacts/log/final-status/result → один пакет → read-back verification →
ledger PUBLISHED → удаление конкретной записи inbox. Сетевой retry повторяет доставку,
не исполнение. При lost acknowledgement ledger предотвращает повтор CI.
Legacy config/request v1 с per-repository queues сохраняется для обновления установок.
Схемы: [docs/development/inbox.md](inbox.md), [docs/development/ci-protocol.md](ci-protocol.md).

## История и исполнение

Постоянный receiver каждого проекта из inbox содержит verified bare
cache существующего Git protocol v3. Worker валидирует исходную publication,
восстанавливает текущий tip от последнего доступного full/cache, проверяет наличие
и ancestry job HEAD. Старую публикацию можно проверить даже после удаления её
старого bundle: commits остаются достижимыми из сохранённого полного checkpoint.

Под коротким локальным cache lock создаётся отдельный Git repo без постоянных
alternates; импортируется exact SHA и выполняется detached checkout. Время CI
не удерживает cache lock. Пользовательский repo не используется как build directory.

CI v2 выполняет выбранный YAML через act с изолированными копиями checkout для jobs.
Общий timeout обеспечивает executor, результат act без завершённых успешных jobs
не даёт PASS. Artifact store act собирается в проверяемый zip. Подготовленный checkout
и HEAD проверяются после исполнения; пользовательский worktree не меняется.
Base images разрешаются в immutable local IDs до capabilities; после изменения
act/image нужен restart. Проверяемый environment report сопровождает result.
Проверка host checkout не инспектирует изменения копий внутри контейнеров при
`--bind=false`. Namespace GitHub передаётся из origin через request, без credentials.
Legacy v1 исполняет зарегистрированные argv/cwd/env stages на host с прежними
blocking/non-blocking правилами. Workflows доверенные; Docker daemon доступен act.

## Прогресс и консоль

Executor читает объединённые stdout+stderr как bytes в локальный build.log,
не накапливает весь лог в памяти и не вызывает rclone. Независимый publisher
передаёт status/heartbeat с poll_active_seconds; локальный heartbeat обновляется
раз в 5 секунд без сетевых запросов. Новые log-chunks/events не создаются.

После завершения worker собирает один immutable result-<sha256>.zip: package.json,
result.json, final-status.json, полный build.log и artifacts. Агент скачивает
один пакет. Общий reader проверяет hash из имени, identity/PASS gates и каждый
внутренний файл; затем повторно проверяет отмену. Старые результаты читаются
по прежнему контракту, без переписывания данных на Drive.

Удалённый follow показывает stage/heartbeat, затем полный проверенный лог.
Cursor хранит hash итогового лога и смещение в bytes; --restart сбрасывает его.
Локальный worker job logs сохраняет live-консоль без Drive. Binary bytes не
преобразуются; текстовый fallback UI использует UTF-8 replace.

## Ledger и recovery

SQLite ledger с WAL и synchronous FULL хранит job/run IDs, immutable request,
последовательность обнаружения, state, Linux PID/start_time/boot ID исполняемого процесса.
State/spool размещены в постоянном XDG_STATE_HOME; disposable cache — XDG_CACHE_HOME.
Atomic writes используют fsync файла, rename и fsync каталога.

```text
DISCOVERED → CLAIMED → RESTORING → RUNNING → FINALIZING
                                         ↓
                                  RESULT_READY → UPLOAD_PENDING → PUBLISHED
```

После crash до RUNNING подготовку можно повторить. RUNNING/FINALIZING без durable
result дают INTERRUPTED без слепого rerun. Для остановки известного остаточного
процесса проверяется Linux identity, чтобы не убить чужой reused PID. Durable result
имеет приоритет над state ledger: допубликовывается даже при crash между fsync result
и записью RESULT_READY. Foreign claim/lost ledger требуют ручной диагностики.

Служба `gdi-worker.service` — `systemd --user`, Restart=on-failure,
KillMode=mixed, TimeoutStopSec=120, stdout/stderr в journal. Явная install
сохраняет абсолютный Python venv и config; start делает enable --now. Нормальный stop
запрещает новые jobs, текущий заканчивается до системного deadline; форсированное
прерывание будет диагностировано при restart. Foreground вне systemd при SIGKILL
имеет ограничения очистки orphan descendants. STOP markers не используются.
Подробнее: [docs/admin/worker.md](../admin/worker.md).

## GC и границы релиза

Apply-GC требует согласованной паузы всех клиентов и worker. Любой queue marker,
неполный job, неподтверждённая поддерживаемая отмена или отсутствующий terminal
result/artifact блокирует применение. Поздний обычный PASS не снимает эту защиту;
результат из cancelled/ учитывается вместе с marker и его artifacts.
CI snapshot перепроверяется после восстановления сохраняемой Git-истории и после
удалений. GC bundles сохраняет manifests и не удаляет CI artifacts/spool.
Старым gdi 0.2.1 нельзя выполнять GC на CI remote: обновить все машины до 0.3.

Проверки используют настоящие временные Git repos, fake transport для fault injection
и настоящий rclone local backend с worker отдельным процессом. Цикл FAIL → log →
исправленный commit → PASS и точный pull проверяются без Google credentials.
Реальный Google Drive/host service проверяется отдельно в разрешённом окружении.

Следующие этапы: CI retention/local spool quotas, оптимизация listings/changes API,
дальнейшая изоляция исполнения. Ограничения и оставшиеся проверки: [TODO.md](../../TODO.md).

## Work lifecycle — текущая реализация

Agent work использует общий work validator и неизменённый publication core; сетевого
клиента внутри agent_work нет. Operator import использует Exchange для восстановления
и публикации, native Git для three-way merge и отдельный временный worktree.
Подробности и текущие validation/retention ограничения: [docs/user/work.md](../user/work.md).
Work lifecycle включён по умолчанию при `remote create` нового пустого remote;
на существующих remote включается явно после обновления всех клиентов. Retirement удаляет
папку work ref, сохраняя необходимые CI chains в metadata archive; общий GC snapshot
учитывает такие архивы как защищённые histories. Source/scope и software evidence
фиксируются в TODO_004; runtime публикация выполняется отдельно.
