# Эксплуатационная проверка v2 в отдельных fixtures

У каждого запуска собственные временные Git
репозитории, worker ID/state/cache, общий root и проект. Обычный unittest не обращается
к Google Drive и не запускает Docker; интеграции включаются явными environment flags.
В начале каждого блока задайте `INSTALL_DIR` — абсолютный путь к исходникам gdi.

## Обычные init, clone и remote create

```bash
INSTALL_DIR="/путь/к/gdi"
cd "$INSTALL_DIR"
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_repository -v
```

Проверяются локальный init без rclone, повторная инициализация с сохранением
Git-состояния и подключений, linked worktrees и исключение `.gdi` из `git add .`.
Clone проверяется на полной и incremental истории, нескольких ветках, неверном ID,
повреждённом bundle, прерывании, замене remote и появлении файлов в целевой папке.
Занятые и символьные цели, а также текущий каталог оболочки отвергаются.
Отдельный цикл настоящего CLI `init → remote create → push → clone` использует
local backend rclone через CLI и native RC, без Google credentials. Проверяется,
что clone/remote add не меняют удалённые файлы, а push не создаёт отсутствующий remote.
Этот модуль также входит в общий discovery, запускаемый через `bash test.sh`.

## Отмена и замена worker без сети

```bash
INSTALL_DIR="/путь/к/gdi"
cd "$INSTALL_DIR"
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_ci_cancel tests.test_agent_ci tests.test_gc.GcTests -v
```

Эти проверки используют временные git-репозитории, fake transport и тестовый runner.
Проверяются отмена до запуска и во время исполнения, offline очередь A и явная
замена на B, сохранение submission/истории, отказ неподдерживаемого worker,
канонические bytes marker и совпадение identity. Поздняя отмена проверяется после
подготовки локального PASS, во время artifact/result upload и после потерянного
ответа; restart продолжает доставку CANCELLED без повторного исполнения.
Клиент и агент блокируют поздний PASS, проверяют полный cancelled/result и его
лог, учитывают claim и сохранённый marker. GC блокирует неподтверждённую отмену.
Агентские команды проверяются без rclone. Автоматическое обнаружение и перенос
проверяются отдельно ниже.

На настоящем Drive отдельно проверяйте разрешённый изолированный проект с
двумя разными worker_id, актуальным gdi на обоих host и у агента. Используйте
команды из [agent.md](../user/agent.md) либо [ci.md](../user/ci.md), сохраняйте job IDs и планы.
Пройдите сценарий отмены offline A, явной замены на B и последующего возвращения
A, затем сценарий отмены во время доставки результата. Проверяйте полный
CANCELLED старой попытки, результат новой и отсутствие повторного запуска старой;
ручное удаление submission/inbox/claim не является проверкой отмены.
Локальные fixtures сами эту проверку Drive/host не подтверждают.

## Автоматический выбор и перенос по таймауту

```bash
cd "$INSTALL_DIR"
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_scheduling tests.test_follow_cursor tests.test_heartbeat -v
```

Изолированные fixtures проверяют свежесть idle/busy heartbeat, capabilities/revision,
метки/platforms, load/round robin/preferred/current и pinning. Проверены выключенный
A до старта, потеря связи после claim, продолжающий исполнение A без сети,
возвращение A после PASS на B и два активных workers. Также проверяются история,
backoff/лимит, confirmed_stop/never, отказ при конфликте successor, повтор доставки
с теми же bytes и полный агентский цикл через snapshots/inbox proof.
Молчание логов со свежим heartbeat не вызывает переноса; ошибки чтения Drive
не превращаются в доказательство отмены. Новая отправка проверяется одним inbox
proof; follow использует сохранённый исходный запрос и свежие status/result, без downloads request/ready.
Диагностика проверяется для старого/отсутствующего/ошибочного heartbeat и часов
впереди клиента, перехода FRESH → STALE без обновления timestamp, несовместимых
profiles/revisions/меток/platforms и агентского snapshot без status download.
Старый heartbeat не изменяет RUNNING и не помечает проверенный PASS устаревшим.

Для проверки на настоящих двух host используйте отдельный разрешённый проект,
обновлённые workers и одного coordinator по [scheduling.md](../admin/scheduling.md).
Повтор без подтверждения остановки разрешайте только для повторяемого CI.
Эти fixtures не подтверждают работу распределённой блокировки на Drive.

## Локальный CLI и настоящий act

Укажите абсолютный путь к act **v0.2.89**; rclone должен находиться в PATH:

```bash
INSTALL_DIR="/путь/к/gdi"
cd "$INSTALL_DIR"
GDI_TEST_ACT=/absolute/path/act PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_v2_cli.LocalV2CliTests -v
```

Проверяется полный CLI цикл FAIL → console → исправленный commit → PASS → pull
точного SHA, matrix/needs/optional failure, namespace GitHub и тестовый secret.
Отдельно проверяются timeout, SIGINT с завершением текущего job и SIGKILL/restart
с INTERRUPTED без повторного исполнения. Runner использует `-self-hosted`; Docker
совместимость этим запуском не подтверждается. Act открывает локальные servers
artifacts/cache; окружение должно разрешать bind TCP.

## Реальный Docker runner

Docker должен быть установлен и доступен пользователю. Загрузите образ с Node/Python,
совместимый с act, затем включите только Docker fixtures:

```bash
INSTALL_DIR="/путь/к/gdi"
cd "$INSTALL_DIR"
docker pull catthehacker/ubuntu:act-latest
GDI_TEST_ACT=/absolute/path/act GDI_TEST_DOCKER=catthehacker/ubuntu:act-latest PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_v2_cli.DockerV2CliTests -v
```

Проверяются matrix/needs, secrets, actions/checkout@v4 и upload-artifact@v3/@v4,
сбор artifact store, exact pull, SIGKILL и cleanup containers act. Actions скачиваются
из GitHub; нужен доступ к сети. Совместимость другого workflow/action оценивайте
отдельно. После успешного запуска можно закрепить полученный digest образа в config.
Те же Docker fixtures включены отдельным job в `.github/workflows/ci.yml`.
Для Docker fixtures лимит исполнения составляет 600 секунд, чтобы первая загрузка
external actions не обрывала проверку. CLI wait допускает 720 секунд; обычные
локальные fixtures сохраняют короткие лимиты. Для настоящего Drive CLI subprocess
допускает 900 секунд из-за отдельных rclone metadata/upload операций.

## Настоящий Google Drive

Только в разрешённой отдельной папке Drive. Пример для локального remote `rclone:`:

```bash
INSTALL_DIR="/путь/к/gdi"
cd "$INSTALL_DIR"
GDI_TEST_ACT=/absolute/path/act GDI_TEST_DRIVE_ROOT=rclone:gdi-acceptance PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_v2_cli.LocalV2CliTests.test_fail_fix_pass_and_pull_via_cli -v
```

Этот запуск создаёт на Drive уникальную подпапку `gdi-v2-cli-*` с проектом, inbox,
capabilities и CI artifacts. Она сохраняется для ручной проверки; локальные fixtures
удаляются. Исходные repository remotes и credentials не изменяются. Rclone может
обновить OAuth token в своей конфигурации. Для проверенного Docker окружения можно
совместно задать `GDI_TEST_DOCKER` и выбрать `DockerV2CliTests`.

## Systemd и длительная эксплуатация

После проверки foreground runner настройте отдельный постоянный host config,
абсолютные act/Python/rclone paths и dedicated Drive root. Команды установки и
настройки user service: [worker.md](../admin/worker.md), [INSTALL.md](../admin/INSTALL.md).
На машине владельца требуется подтвердить:

1. `worker check --runtime`, доступ к Drive и capabilities в нужном root.
2. Install/start/status и CLI цикл через службу; stdout/stderr находятся в journal.
3. `worker stop` во время job: завершение до TimeoutStopSec или INTERRUPTED после restart.
4. Logout/reboot при выбранной политике linger; worker возвращается и не повторяет CI.
5. Достаточное место под state/spool/cache; CI logs и artifact retention пока ручные.

User service, linger и reboot меняют состояние реального host. Автоматические
fixtures не объявляют эти проверки выполненными. Итоговый статус сохраняется в
[TODO.md](../../TODO.md) с версиями, командами и фактическими результатами.

Для уже установленной **отдельной acceptance-службы** есть opt-in проверки.
В её config должны быть Docker platform и `secret_names: ["GDI_FIXTURE_SECRET"]`,
а в приватном EnvironmentFile — `GDI_FIXTURE_SECRET=fixture-value` и нужные host
proxy/PATH/rclone настройки. Служба должна быть активна перед запуском:

Для сетевых acceptance fixtures задайте `TimeoutStopSec=900` через unit override:
штатная остановка ждёт не только CI, но и доставки его artifacts/result в Drive.
Процесс, запускающий тесты, также должен иметь доступ к Docker socket; после
изменения групп в текущей сессии можно запускать тесты через `sg docker`.

```bash
INSTALL_DIR="/путь/к/gdi"
cd "$INSTALL_DIR"
GDI_TEST_ACT=/absolute/path/act GDI_TEST_SERVICE_CONFIG=/absolute/path/acceptance-worker.json PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_v2_cli.ServiceV2CliTests -v
```

Fixtures создают уникальные проекты в `projects/gdi-v2-cli-*` общего root службы.
Проверяются FAIL → fix → PASS/exact pull с Docker/artifacts, штатный stop во время
job и SIGKILL всей systemd control group с recovery в INTERRUPTED без rerun.
После terminal result проверяется отсутствие принадлежащих checkout containers;
тест не выполняет дополнительную cleanup, которая могла бы скрыть ошибку worker.
Remote проекты и постоянный spool остаются для проверки; служба остаётся включённой.
Эти тесты останавливают/перезапускают `gdi-worker.service`, поэтому используйте только
выделенную acceptance-службу. Logout/reboot по-прежнему проверяются отдельно владельцем.
