# Совместный выпуск Manager и Store

Для общей приёмки нужен успешный `release-rehearsal` Manager и успешный
`Prepare release` Store с опубликованным образом. По умолчанию CRM сохраняет
образ и меняет монтирования Manager и каталога инструментов. Для смены образа
CRM в том же окне нужны согласование точной версии CRM в составе пакета,
успешный CI этой версии и проверка переключения и отката в изоляции.
В разработке достаточно изолированных данных и тестов. Регистрация транзакции
на MNG1 и запуск `Deploy VPS` относятся к согласованному окну.

## Подготовка транзакции

В разрешённом окне установи проверенный `scripts/autostop-joint-release.py`
как root-owned `/usr/local/sbin/autostop-joint-release` с mode 0755.
Подготовь закрытый каталог `/var/lib/autostop-joint-release/<uuid>` с mode
0700 и положи в него `plan.json` с mode 0600. UUID в нижнем регистре передаётся
в `Deploy VPS` как `joint_release_id`. Остальные inputs — точный
`candidate_sha`, успешный `preparation_run_id` и `verify_restore=true`.

Манифест содержит `format=autostop.joint-release.v1`, `joint_release_id`,
`expires_at` (Unix timestamp), `store_revision`, `store_image`,
`previous_store_revision`, `previous_store_image`, `manager_revision`,
`previous_manager_revision`, `manager_snapshot`, `work_snapshot`,
`previous_manager_snapshot`, `previous_work_snapshot`, `crm_revision`,
`crm_image` и `host_sha256`. SHA коммитов полностью, digest образов с
префиксом `sha256:`, пути snapshots физические. Перед утверждением сверь
размеры и время резервного копирования, восстановления и переключения.
Сохрани штатный резерв времени Deploy VPS для отката.

При смене CRM укажи целевые `crm_revision` и `crm_image`, а также оба
исходных значения `previous_crm_revision` и `previous_crm_image`.
Перед остановкой сверь исходную пару с работающим контейнером. Сохрани
прежний образ и привязки до приёмки. Проверь обе версии с соответствующими
Manager, Store и настройками планировщика. Версия в `isolated-restore.json`
относится к моменту копирования. В отчёте `prepare-recovery.py inventory`
сверь ожидаемую версию копии `expected_backup_crm_revision`, подтверждение
`joint_restore_recorded` и итоговую версию `release_revisions.crm`.

Установи `scripts/run-joint-release-host.py` как `host` в этом каталоге с mode
0700. В закрытом `host-commands.json` укажи по одному непустому списку
команд для каждого этапа ниже. Команда — массив argv с абсолютным путём
проверенного исполняемого файла. Запиши SHA-256 этого файла в
`host_commands_sha256` манифеста. Используй заранее проверенные операции
из [регламента M2](m2-server-update.md#обслуживание-с-остановкой-приложений).
Оба хеша и ожидаемые состояния подготовь до запуска workflow. GitHub inputs
передают координатору идентификаторы и путь его собственной Store копии или
маркера. Команды и учётные данные остаются на хосте.

## Этапы хоста

| Этап | Что подтверждает успешный выход |
| --- | --- |
| `hold` | CRM ingress закрыт, CRM maintenance marker установлен. Manager Store drain, scheduler, J1, Bridge/Wake и их cgroups проверены по правилам M2. Очереди, незавершённые эффекты, исходный duty/hold и состояния служб сохранены. Все Manager/CRM writers остановлены. |
| `snapshot` | После остановки Store создана одна закрытая копия Manager/CRM в `backup/`. В её `SHA256SUMS` входят `crm-data.tar.gz`, `manager-runtime.tar.gz`, `scheduler-registry.sqlite3` и `isolated-restore.json`. Проверка восстановления изолирована; receipt содержит исходный `crm_revision` и true для `crm_restore_verified`, `manager_restore_verified`, `scheduler_sqlite_verified`, `work_sqlite_verified`, `m2_current_state_verified`. |
| `activate` | Новые Manager и Work snapshots и Wake pin установлены с проверкой прежних привязок. CRM запущена на целевых SHA и digest с новыми read-only монтированиями, сохраняя закрытый вход. Bridge и Wake готовы под паузой. Планировщик и внешние источники работы остаются удержаны. |
| `accept` | Сверены процессы, CRM mounts, health/auth, private network и закрытая запись, Bridge/Wake и очереди. Текущая ревизия Alembic в базе Store совпадает с `head` из исходников выбранного Store SHA. Из закрытого контура `mcp-probe --store-release-check` проверяет полный MCP manifest и две Store операции чтения. |
| `rollback` | Возвращены прежние Manager и Work привязки, прежний Wake pin, исходный образ CRM и его монтирования. CRM запущена под тем же закрытым входом для проверки Store network. Данные рабочих очередей сохраняются. Store возвращает свою PostgreSQL и файлы своей процедурой. |
| `check-rollback` | Подтверждены прежние SHA, CRM mounts, закрытая запись, здоровье Store и приватная авторизация. Для старого Store, который разрешает только анонимный smoke под маркером, допустима проверка protected endpoint с ожидаемым 401. |
| `open` | Восстановлен только приём, удержанный этой транзакцией. Исходные состояния duty/hold, watchdog и таймеров сохраняются. |

Команды этапа должны завершаться с ошибкой при несовпадении доказательств и
оставлять закрытый приём при неизвестном исходе. Не делай из фазовых команд
самостоятельные запуски workflow. Из приватного `receipt.json` сверяй SHA
манифеста, состояние этапа и хеши обеих копий. Положительный Store marker
открывает Store только после `accept`. После этого автоматическое восстановление
снимка отключено. Ошибка `opened` требует сверки фактических процессов и
открытых каналов.

Если остался `active.json`, новые Store выпуски заблокированы. Сначала
проверь receipt, Store marker, работающие контейнеры и паузы. Восстанавливай
доступ после проверки фактического состояния и защитных копий. Совместная
копия Store закреплена `.joint-release-pin` до отдельно проверенной замены.
