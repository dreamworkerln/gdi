# TODO_012 — Автопереключение на env proxy при response-header timeout

Дата 2026-11-12. База dev@13adde627c3a280ac37109e083ce2a82d78b4ce3.
Источник: оператор показал ошибку push после 100% ZIP и уточнил требование
автодетекта/переключения на proxy из env.
Status IMPLEMENTED; Implementation DONE; Validation PASS локального test.sh:
532 tests, 527 PASS / 5 opt-in SKIP. Real Drive acceptance открыт.

## Диагностика и контракт

Локальный packet 553567e0b523593caa0b4ed0c01aa0de78e57bbaa44bc487129a7b2ea426586d
имеет 1090691 bytes, SHA256 совпадает с сохранённым plan; phase UPLOADING.
Эта отправка не дошла до update head. Наличие packet на Drive не проверялось.
GDI задаёт timeout 60 s; в rclone v1.75.1 fs/fshttp/http.go этот timeout используется
как ResponseHeaderTimeout. Источник задержки Google/сеть/proxy не установлен.

Автодетект env/systemd/shell proxy уже был реализован. Дефект: network_error
пропускал буквальное `net/http: timeout awaiting response headers`, хотя другой
вариант timeout из Go HTTP был учтён. Поэтому NetworkRoutes не переходил к
доступной альтернативе после данного сбоя.

Исправить классификацию, сохранив порядок выбора/кеш успешного маршрута,
HTTPS_PROXY/https_proxy/ALL_PROXY/all_proxy, NO_PROXY, один проход по кандидатам
и отсутствие proxy URL/паролей в журнале и state. Для RC переключать весь transfer
с restart daemon под новым env, а не повторять local job/status в другом daemon.
Уже существующие immutable/checksum параметры upload сохраняются.
Timeout, протокол v4, миграции и количество обычных успешных Drive-операций не меняются.

## Реализация и проверки

- [x] Добавлен точный маркер response-header timeout в network_error.
- [x] Добавлены четыре regression tests: env variants/cached direct и запоминание
  proxy; CLI retry с новым env; RC async upload и daemon restart; каждый маршрут
  только один раз при повторных таймаутах. Проверки redaction и NO_PROXY включены.
- [x] Документация worker обновлена; git diff --check и ast.parse PASS.
- [x] Полный test.sh по запросу оператора, require_escalated, без наблюдения:
  532 tests за 372.544 s, 527 PASS / 5 opt-in SKIP, exit 0.
- [ ] Реальный Google Drive acceptance по отдельному разрешению.

После разрешённого прогона оператор отдельно запросил Git commit всех изменений.
Push, deploy, перезапуск worker и запросы Drive здесь не выполнялись.
Исходные файлы service .gdi и кеш предпочтений сети не редактировались вручную.
Проверено исходное сопоставление маркеров: ошибка не распознавалась. После
исправления локальный полный прогон PASS с пятью opt-in SKIP. Исходники rclone сверены
с официальным tag v1.75.1, fs/fshttp/http.go (ResponseHeaderTimeout = ci.Timeout).

Лог: `/tmp/gdi-proxy-tests-20261112-YvRkaT/output.log`, exit-code: 0.
Исполняемые исходники и tests после старта прогона не менялись. Рабочая правка
относительно BASE 13adde6 сохранена в source.patch/source.patch.sha256 рядом
с логом перед commit; обновлённые после проверки TODO/реестр входят в этот снимок.

## Увеличение timeout по запросу оператора 2026-11-13

Повторный push packet 1b1f7f2c2495260c02f3327a8902fb8a4f07301c30bdd60e73cdaf1ccda28b6c:
после отправки 3314533 bytes direct дал response-header timeout около 60 s,
proxy — i/o timeout около 60 s, затем direct — DNS server misbehaving.
План остался UPLOADING, pointer не записан. Связь с блокировкой Google не доказана.

По явному запросу defaults CLI/RC и worker config увеличены:
connect_timeout_seconds 10 -> 20, timeout_seconds 60 -> 180.
Локальный RC metadata deadline имеет запас 30 s к rclone timeout (не меньше
прежних 180 s); явный RcServer(timeout=...) сохраняет приоритет.
Для больших передач по-прежнему нет общего wall-clock deadline.
Retries/tpslimit и network route policy не менялись. DNS эти настройки не лечат.
Оператор явно отменил тесты для данной правки и разрешил restart worker после неё.
Implementation DONE; Validation для этого изменения NOT RUN (tests запрещены).
Предыдущий full PASS относится к прежней revision, не к этой правке.

Локальный worker.json обновлён атомарно; backup:
/tmp/gdi-worker-before-timeout-20261113.json (0600).
По явному указанию operator выполнен systemctl --user restart gdi-worker.service:
active/running, MainPID=684151. Tests не запускались; ast.parse и diff --check PASS.
После проверки diff оператор отдельно запросил commit всех изменений.
Push/deploy этой правки не выполнялись; тесты не запускались по указанию.

## Увеличение до 300 s (2026-11-13)

После успешного push upload job занял 180.05 s (16:20:13.838–16:23:13.886),
ошибок таймаута не было; точный запас HTTP response-header timeout из лога
не определяется. Оператор запросил timeout 300 s, commit, без тестов.
Defaults CLI/RC/worker и локальный worker config обновляются до 300 s,
connect timeout остаётся 20 s. RC metadata deadline по прежней формуле 330 s.
Предыдущее разрешение restart после изменения timeout сохраняется.
Tests NOT RUN по указанию; проверка syntax/diff отдельно. Git push не разрешён.

Worker config обновлён атомарно, backup:
/tmp/gdi-worker-before-timeout300-20261113.json (0600).
Restart выполнен, active/running, PID 691090. ast.parse/diff --check PASS;
тесты не запускались. В commit включены и ранее незафиксированные записи
реального cache restore TODO_015, как предписывает политика commit всех изменений.
