# TODO_015 — Бессрочное хранение CI cache и fallback восстановления

Дата: 2026-11-13. Источник: оператор попросил отключить протухание скачанных
зависимостей и согласовал restore-keys, чтобы изменение hash workflow/config
не требовало повторной загрузки всей toolchain.
База GDI: 7d22c82. Status IMPLEMENTED; Implementation DONE локально; Validation PASS локального полного GDI и Go cache/artifacts; режим активирован в worker, real save/restore acceptance открыт.

## Контракт

Локальный act v0.2.89 с существующим PR6115 сохраняет завершённые cache entries
бессрочно: отключить удаление по CreatedAt/UsedAt и удаление старых дубликатов.
Очистка незавершённых загрузок остаётся (не считать их сохранённым кешем).
Не подменять timestamps, не чистить cache data/bolt.db, не менять текущий CI.
Исправление сохраняет формат кеша и существующие данные.

Chatter workflow: restore-keys по OS/arch/exact Python version, без hash файлов.
Primary key сохраняет hash: новая комбинация после успеха получает свою запись.
Уже работающий CI выполняет старый workflow и старую сборку act.
Кешированные зависимости не монтируются с хоста напрямую.
Постоянное хранение завершённого кеша не гарантирует cache hit при изменении
Python/OS/arch или cache-version actions/cache и не сохраняет несохранённый job cache.

## Текущее состояние

В исходном /home/dream/coding/c++/lora-sack/.github/workflows/chatter-ci.yml,
ветка dev_chat_binary, добавлены только две строки restore-keys; дерево до правки
было чистым. Checkout работающего CI не изменён. git diff --check PASS.
Исходники act v0.2.89 загружены в /tmp/gdi-act-forever;
подтверждён SHA256 649cd5b91cad870871d2283fb3ad95c8fa1d5ced7a1db8d7b346d1a7dcd3ec71.
Временный Go toolchain загружен с go.dev и проверен по официальному SHA256.
Тесты, commit, push/deploy не запускались. Текущий CI не останавливался.

## Приёмка

- Завершённые записи возрастом 7/30+ дней и старые дубликаты не удаляются GC.
- Незавершённые записи по прежним правилам очищаются; lookup/restore сохраняются.
- Новая сборка сохраняет PR6115 и формат cache-server.
- Подготовить отдельный бинарник и SHA256; не заменять выполняющийся act.
- Активация после окончания текущего CI и его доставки требует явного restart.
- Реальная проверка restore/save остаётся отдельным gate.

Добавлен tools/act-v0.2.89-cache-forever.patch: ACT_CACHE_KEEP_FOREVER=1
отключает eviction завершённых записей после уборки incomplete uploads.
Существующий PR6115 применён отдельно и сохранён. Новый act собирается отдельно
в /tmp/gdi-act-forever/act-v0.2.89-pr6115-cache-forever, build.log рядом.
GDI workflow.prepare задаёт эту переменную только host act, не job container.
Добавлены Go regression test на old/unused/duplicate/payload preservation и
incomplete cleanup, Python regression на передачу host policy. Тесты НЕ запускались.
Документация объясняет совместимость старого binary (игнорирует env) и активацию.

## Сборка и подготовка активации

Go 1.27.4 linux/amd64 взят с go.dev/dl, официальный SHA256:
7226736c2339719cda28fbf3a54d71aa63bcefe376e98cef00034268dab24840.
Исходный act tar SHA256 совпал с закреплённым в docs/admin/act-compatibility.md.
PR6115 и cache-forever patches применены. Build с CGO_ENABLED=0,
GOTOOLCHAIN=local, trimpath, main.version=0.2.89 завершился exit 0.
Лог /tmp/gdi-act-forever/build.log; build-exit-code рядом.
Новый бинарник установлен ОТДЕЛЬНО:
/home/dream/.local/bin/act-v0.2.89-pr6115-cache-forever
SHA256 737f4ef2a929701ef54a13383166e290813ac9137680c3592e84ba445cf502bf.
--version: act version 0.2.89.

Старый исполняемый файл, worker.json и служба не изменялись; работающий CI
не прерывался. Новый режим ещё НЕ АКТИВЕН в службе: нужны отдельно разрешённые
проверки, затем после окончания текущего CI/доставки переключить act_executable
и restart worker. Не объявлять бессрочное хранение включённым до этого.
Python ast.parse, reverse git apply --check, git diff --check PASS.
Тесты не запускались. Chatter workflow изменён только в исходном checkout,
не опубликован; его fallback заработает после обычной публикации пользователем.

## Разрешённые проверки новой сборки

Первый GDI targeted run: опечатка test_workflow_contract (такого модуля нет),
остальные tests PASS. Повтор с tests.test_runner: 43 tests за 16.162 s, OK,
exit 0; /tmp/gdi-act-forever/gdi-tests-fixed.log и gdi-tests-fixed-exit-code.

Первый Go run: artifacts PASS; три upstream cache tests не смогли определить
outbound IP среды до выполнения проверок кеша. Исправлены ТОЛЬКО fixtures:
StartHandler с явным 127.0.0.1 вместо автодетекта адреса. Изменения включены
в tools/act-v0.2.89-cache-forever.patch. Production-код и собранный бинарник
не менялись после сборки; их повторная сборка из-за test-only правки не нужна.
Повтор go test -short -count=1 -v ./pkg/artifactcache/ ./pkg/artifacts/ с
require_escalated: оба пакета PASS, exit 0; TestCompletedCacheKeptForever PASS.
Лог /tmp/gdi-act-forever/go-tests-loopback.log и go-tests-loopback-exit-code.
Полный набор GDI после этой задачи не запускался; real save/restore acceptance
новой сборки пока не выполнялся. Worker config/restart не изменялись.

Текущий Chatter CI 1b7b36fd709146dc9fec5f818f459c30 завершился TIMEOUT в
15:37:11 MSK, результат опубликован 15:37:33. Кеш после него не сохранён.
Найден старый complete archive от 9 ноября, 1080581990 bytes, key
chatter-qa-linux-x64-py-3.12.15-075ed32f07a35bd7477017f489bb2dd164312157a47154aa3fd6a8948e272f11.
Новый restore-keys совместим с этим ключом. Пользовательскую публикацию workflow
и отдельную активацию act всё ещё нужно выполнить; не объявлять их выполненными.

## Полный прогон, commits и активация

Полный ./test.sh с require_escalated: 573 tests за 419.373 s,
OK (skipped=5), exit 0 — 568 PASS / 5 opt-in SKIP.
Лог /tmp/gdi-full-cache-forever-20261113-pHHVMd/output.log;
exit-code рядом. База GDI 7d22c82 плюс source/test changes текущего commit.
Исходники и tests после старта прогона не менялись; обновлены записи validation.

Оператор разрешил commits обоих репозиториев, переключение act и запуск службы;
push выполняет сам. Chatter workflow commit aed88568 в dev_chat_binary,
его дерево чистое. GDI commit оформляется с этой записью.
Worker.json act_executable переключён на проверенный cache-forever binary,
SHA256 подтверждён. Backup /tmp/gdi-act-forever/worker-before-switch.json (0600).
Служба запущена 2026-11-13 15:54:32 MSK, active (running), PID 681525.
Предыдущий CI был завершён и результат доставлен до переключения.
Старый act не перезаписан. Push/deploy/runtime публикация не выполнялись.
Новая политика действует для последующих запусков act; end-to-end restore/save
в новом CI ещё не проверено. Workflow fallback требует публикации пользователем.

## Реальный restore и исправление CI contract

По отдельному запросу оператора отправлен job 22c010444b3045b893cee32839f52b97,
ref dev_chat_binary, head dc98f00f86f977f6469e3b9a698bad4620791db5.
2026-11-13 16:16:29 MSK: Cache restored successfully, restored key
chatter-qa-linux-x64-py-3.12.15-075ed32f07a35bd7477017f489bb2dd164312157a47154aa3fd6a8948e272f11.
Fallback restore реальным act подтверждён. Job затем FAIL в worker-tests:
старый chatter/ci/test_ci_contract.py запрещал restore-keys. Это пропущенная
при изменении workflow contract-проверка. Исправлена на позитивный контракт:
primary key содержит hash, единственный fallback сохраняет OS/arch/exact Python.
Репозиторий Chatter, dev_chat_binary; исправление затем закоммичено 363d4552
и опубликовано оператором: push завершился 16:23:18 MSK без повторного запуска.
Локальная проверка python3 -m unittest discover -s ci -p 'test_*.py' -v
с require_escalated: 65 tests за 1.609 s, OK; лог
/tmp/chatter-cache-contract-fixed-20261113.log. Повторный Drive CI не отправлялся.
Новая запись cache/save и полное прохождение прошивки остаются открыты.
