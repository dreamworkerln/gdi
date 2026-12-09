# Разработка и проверки GDI

Задайте `INSTALL_DIR` — абсолютный путь к папке с исходниками gdi.

```bash
INSTALL_DIR="/путь/к/gdi"
cd "$INSTALL_DIR"
python3 -m gdi --help
bash test.sh
```

`test.sh` запускает весь набор тестов из корня проекта независимо от текущего
каталога. Если `GDI_TEST_ACT` не задан и `act` доступен в PATH, скрипт подхватывает
его для integration tests. Аргументы передаются `unittest discover`, например
`bash test.sh -k deploy`. Docker и проверки установленной службы требуют явных
настроек окружения, описанных в [acceptance.md](acceptance.md).

Новые tests используют реальные временные Git repositories и fake transport; при наличии
rclone также проверяется настоящий CLI с local backend, без Google credentials.
Проверяются пропущенные дельты, checkpoints, повторные операции без загрузок, потеря
кеша, resume после ошибки, merge с несколькими prerequisites и повреждённые данные.
GC tests проверяют все ветки, старые базы дельт, восстановление без кеша, отказ при
повреждении/изменении remote и повтор после частичного удаления.
CI tests проверяют отдельный постоянный worker, FAIL → log → исправление → PASS,
точный pull, upload/restart recovery, timeout descendants, binary log, пакет результата, artifact
checksums и защиту GC. Для тестов достаточно стандартной библиотеки.
Версия act закрепляется полем `act_version` (по умолчанию `0.2.89`). Перед запуском
worker образы из `platforms` должны быть загружены через `docker pull`. Worker
включает фактический SHA256 act, Docker daemon/version и immutable image IDs
в execution revision; выбранные base images запускаются с `--pull=false`.
После обновления act/images перезапустите worker. Отчёт сохраняется в проверяемом
`artifacts/environment.json`. Workflow actions и собственные container images
закрепляются внутри самого YAML. Команда `worker check --runtime` проверяет эту среду.

Сквозные CLI fixtures, Docker/artifact и signal/restart проверки:
[docs/development/acceptance.md](acceptance.md).
Реальный Google Drive и установка службы на host требуют отдельной проверки в
разрешённом окружении; тесты rclone local не подменяют её.

Лицензия: [GPLv3](../../LICENSE).
