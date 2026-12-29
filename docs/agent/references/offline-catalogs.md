# Офлайн-каталоги запчастей

Сценарий: [E4](../modules/E4.md). Source: [offline_catalogs.py](../../../autostop_manager/offline_catalogs.py). Private index — `data/offline_parts_catalogs/catalog_index.json`, производный текст — соседний text/. Root по умолчанию рядом с `AUTOSTOP_MANAGER_DB`; отдельный разрешённый release может задать абсолютный `AUTOSTOP_OFFLINE_CATALOG_ROOT` на общий cache. Индексация исходников не меняет runtime config.

## Поиск

`search_offline_parts_catalogs`: query (article/OE/обезличенный vehicle profile), необязательные catalog_id/brand, limit 1..20. Full VIN отклоняется. Поиск read-only/local, требует `/usr/bin/rg`, ограничивает время/размер/число файлов/результатов; интернет не вызывается.

Ответ: bounded excerpt, publisher/title/edition/market/limitations, URL без query и PDF page либо XLSX sheet/row. `search_incomplete`/`skipped_catalog_ids` — выбранное множество просмотрено не полностью; `partially_extracted_catalog_ids` — incomplete text extraction. Завершённый OCR сам не делает поиск неполным. OCR match содержит `extraction_method=ocr`, `ocr_unverified=true` и требует сверки с исходной страницей. Synthetic `[PAGE N]` новых PDF исключается до match count; старый PDF сохраняет точный текстовый поиск.

Готовый текстовый кеш поддерживает LF, CRLF и их сочетание; поиск не переписывает
файлы для нормализации окончаний строк. Ограничения excerpt и исходные локаторы сохраняются.

Первый каталог проверяется сразу. Дальше поиск проверяет до восьми файлов за раз
и пропускает извлечение фрагментов, если в файле заведомо нет искомой строки.
При ошибке этой проверки или замене файла поиск обрабатывает его отдельно.
Сохраняются порядок каталогов, общий лимит времени и предупреждения о неполных данных.

Находка — кандидат: сверяй vehicle modification, engine, market, размеры и VIN/OEM fitment. XLSX числовые форматы могут отличаться от отображаемого артикула; формулы не исполняются, внешние ссылки не читаются. Исходные PDF/XLSX не помещаются в Git.

PDF locator учитывает только полный служебный marker `\f[PAGE N]` на отдельной строке
или реальные form feeds старого текста. Обычная фраза с `[PAGE N]` не меняет страницу
и OCR-происхождение совпадения. Ошибка разрешения root, включая symlink loop, возвращает
`catalog_root_invalid`; такая ошибка отдельного text entry исключает только этот каталог
и оставляет явные признаки неполного поиска.
В legacy-строке formfeed после найденного текста меняет страницу только для следующего
текста. Контекст берётся с той же страницы. Если одна физическая строка содержит текст
нескольких страниц, позиция совпадения неизвестна: такая строка не выдаётся с догадкой
о page/OCR, а `catalog_locator_unavailable` и `search_incomplete=true` отмечают неполноту.
Остальные найденные строки сохраняются; общий `ok` остаётся `true`.

## Pinned release sync

Архив 25 каталогов: [GitHub catalogs-2026-09-25](https://github.com/UgaChavis/AutostopManager/releases/tag/catalogs-2026-09-25), `autostop-parts-catalogs-20260925-public.zip`, SHA-256 `b2b1e40510e91579a5e8e4be90e0d4a2b461122b6a73af27ec4600d4a1ff7ffe` (отдельный sha256 asset).

Проверка каталога — отдельный шаг [подготовки обслуживания](m2-server-update.md).
Из выбранного Manager snapshot сверяются 25 originals/SHA/index/text и synthetic
search. Если кеш готов, download не нужен. При отдельно разрешённой подготовке
пустого кеша используются pinned ZIP с size/SHA check, private import и OCR;
при незавершённом OCR продолжается только он. Старые каталоги сохраняются.
Download/hash/import/OCR/search failure останавливает подготовку. Если запись уже
индексирована, но original/text утрачен или повреждён, sync отказывает без
перезаписи: importer автоматически её не восстанавливает. Запуск старого CRM
orchestrator ради этой проверки не требуется.

Только чтение без download/записи; `runtime_python` заранее задаётся точным
проверенным Python из текущего `ExecStart` Manager:

```bash
manager_snapshot=$(readlink -f /opt/autostop-manager-releases/current)
env PYTHONSAFEPATH=1 PYTHONPATH="$manager_snapshot" "${runtime_python:?Set verified service Python}" "$manager_snapshot/scripts/sync_offline_parts_catalog_release.py" --cache-root /opt/AutostopManager/data/offline_parts_catalogs --verify-only
```

Для отдельно порученной установки используй ту же команду без --verify-only. Скрипт не читает DB/.env, принудительно использует cache-root. Git checkout не содержит каталогов и сам их не импортирует.

## Импорт и OCR

Нужны Python 3.11+, Poppler (`pdfinfo`, `pdftotext`); для пустых страниц ещё `pdftoppm`, Tesseract eng/rus. Verification read-only:

```bash
python scripts/import_offline_parts_catalogs.py --archive /path/to/autostop-parts-catalogs-20260925-public.zip --cache-root /opt/AutostopManager/data/offline_parts_catalogs --verify-only
python scripts/ocr_offline_parts_catalogs.py --cache-root /opt/AutostopManager/data/offline_parts_catalogs --verify-only
```

При порученном изменении убери --verify-only. Importer проверяет пути/CRC/SHA, сохраняет originals и производные файлы в private data, пропускает уже добавленные записи, меняет index последним. PDF извлекается по страницам, empty_pages требует OCR; XLSX потоковый без formulas/external links. OCR меняет только пустые страницы TXT, ставит `[OCR UNVERIFIED: eng+rus]`, обновляет index последним, originals не меняет. Повторный запуск пропускает учтённое и завершает прерванный index update.
