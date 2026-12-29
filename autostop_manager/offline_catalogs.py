"""Bounded, read-only lookup in the local offline parts catalog cache."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .config import get_db_path


CATALOG_ROOT_ENV = "AUTOSTOP_OFFLINE_CATALOG_ROOT"
MAX_QUERY_CHARS = 80
MAX_RESULTS = 20
MAX_CATALOGS = 64
MAX_INDEX_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 1024**3
MAX_TOTAL_BYTES = 4 * 1024**3
MAX_SEARCH_SECONDS = 20.0
MAX_EXCERPT_CHARS = 360
_MAX_DEFERRED_PDF_LINE_CHARS = 4096
_LITERAL_BATCH = 8
# Keep CR out of excerpts and match the same case and line endings on both passes.
_RG_OPTIONS = ("rg", "--no-config", "--no-messages", "--text", "--crlf", "--ignore-case")
_CATALOG_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}\Z")
_VIN = re.compile(r"(?<![A-Za-z0-9])[A-HJ-NPR-Za-hj-npr-z0-9]{17}(?![A-Za-z0-9])")
_PAGE_MARKER = re.compile(r"\A\f\[PAGE[ \t]+(\d+)\][ \t]*\r?\n?\Z")
_RG_MATCH_TERMINATOR = "\x1e"
_VIN_HALO_CHARS = 17
# Longer than the halo, with no overlapping prefix/suffix: rpartition cannot
# mistake source characters in the halo for this added wire separator.
_RG_HALO_SEPARATOR = "\x1f" + _RG_MATCH_TERMINATOR * _VIN_HALO_CHARS
_RG_LEFT_HALO_SEPARATOR = "\x1d" + _RG_MATCH_TERMINATOR * _VIN_HALO_CHARS


def _catalog_root() -> Path | None:
    configured = os.environ.get(CATALOG_ROOT_ENV, "").strip()
    root = Path(configured).expanduser() if configured else get_db_path().parent / "offline_parts_catalogs"
    if not root.is_absolute() or ".." in root.parts:
        return None
    try:
        return root.resolve()
    except (OSError, RuntimeError):
        return None


def _source_url(value: Any) -> str:
    try:
        parts = urlsplit(str(value or ""))
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
            return ""
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))[:800]
    except ValueError:
        return ""


def _safe_text_path(root: Path, entry: dict[str, Any]) -> Path | None:
    catalog_id = str(entry.get("catalog_id") or "")
    raw_path = str(entry.get("text_path") or "")
    if not _CATALOG_ID.fullmatch(catalog_id) or not raw_path:
        return None
    name = Path(raw_path).name
    if Path(name).stem != catalog_id or Path(name).suffix.lower() not in {".txt", ".tsv"}:
        return None
    try:
        path = (root / "text" / name).resolve()
    except (OSError, RuntimeError):
        return None
    return path if path.is_relative_to(root) else None


def _load_entries(root: Path) -> tuple[list[dict[str, Any]], str | None]:
    index_path = root / "catalog_index.json"
    try:
        if index_path.stat().st_size > MAX_INDEX_BYTES:
            return [], "catalog_index_too_large"
        payload = json.loads(index_path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return [], "catalog_index_missing"
    except (OSError, UnicodeError, json.JSONDecodeError):
        return [], "catalog_index_unreadable"
    if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
        return [], "catalog_index_invalid"
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in payload["entries"]:
        if not isinstance(item, dict):
            continue
        catalog_id = str(item.get("catalog_id") or "")
        if _CATALOG_ID.fullmatch(catalog_id) and catalog_id not in seen:
            entries.append(item)
            seen.add(catalog_id)
    return entries, None


def _redact_match_window(window: str, left_halo: str, right_halo: str) -> str:
    """Mask complete VINs overlapping the window, without returning halo text."""
    context = left_halo + window + right_halo
    start = len(left_halo)
    end = start + len(window)
    pieces: list[str] = []
    cursor = start
    for match in _VIN.finditer(context):
        if match.end() <= start:
            continue
        if match.start() >= end:
            break
        pieces.append(context[cursor : max(start, match.start())])
        pieces.append("[VIN REDACTED]")
        cursor = min(match.end(), end)
    pieces.append(context[cursor:end])
    return "".join(pieces)


def _redact_bounded_context(value: str, start: int, end: int, limit: int, *, keep_tail: bool = False) -> str:
    """Mask the original selected interval before discarding either neighbor."""
    redacted = _redact_match_window(
        value[start:end], value[max(0, start - _VIN_HALO_CHARS) : start], value[end : end + _VIN_HALO_CHARS]
    )
    excess = len(redacted) - limit
    if excess <= 0:
        return redacted
    # Boundary replacements can grow. Drop ordinary context, keeping complete
    # labels in order; never slice a label or shift the original raw interval.
    label = "[VIN REDACTED]"
    parts = redacted.split(label)
    indices = range(len(parts)) if keep_tail else range(len(parts) - 1, -1, -1)
    for index in indices:
        count = min(excess, len(parts[index]))
        if count:
            parts[index] = parts[index][count:] if keep_tail else parts[index][:-count]
            excess -= count
        if not excess:
            return label.join(parts)
    # Literal labels in source text can alone exhaust a very short budget.
    return label * (limit // len(label))


def _catalog_file(root: Path, entry: dict[str, Any], budget: int) -> tuple[Path, os.stat_result] | str:
    """Resolve a readable candidate within the remaining budget or return its warning."""
    path = _safe_text_path(root, entry)
    if path is None:
        return "catalog_text_missing_or_invalid"
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return "catalog_text_missing_or_invalid"
    except OSError:
        return "catalog_read_failed"
    if not stat.S_ISREG(info.st_mode):
        return "catalog_text_missing_or_invalid"
    if info.st_size > min(MAX_FILE_BYTES, budget):
        return "catalog_size_limit"
    return path, info


def _file_stamp(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _literal_misses(
    root: Path, entries: list[dict[str, Any]], query: str, deadline: float, budget: int
) -> dict[Path, tuple[int, ...]]:
    """Skip context extraction only for unchanged files with no literal match."""
    if len(entries) < 2:
        return {}
    files = {}
    for entry in entries:
        candidate = _catalog_file(root, entry, budget)
        if isinstance(candidate, str):
            continue
        path, info = candidate
        files[path] = _file_stamp(info)
        budget -= info.st_size
    remaining = deadline - time.monotonic()
    if len(files) < 2 or remaining <= 0:
        return {}
    try:
        probe = subprocess.run(
            [
                *_RG_OPTIONS,
                "--fixed-strings",
                "--files-without-match",
                "--null",
                "--threads=1",
                "--max-depth=0",
                "-e",
                query,
                "--",
                *map(str, files),
            ],
            capture_output=True,
            timeout=min(1.0, remaining),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if probe.returncode:
        return {}
    absent = set(probe.stdout.split(b"\0")[:-1])
    return {path: stamp for path, stamp in files.items() if os.fsencode(path) in absent}


def _rg_matches(
    path: Path, query: str, limit: int, deadline: float, *, is_pdf: bool
) -> tuple[list[tuple[int, str]], str | None]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return [], "search_timeout"
    is_tsv = path.suffix.lower() == ".tsv"
    literal = "".join(f"\\{char}" if char in r"\.^$|?*+()[]{}" else char for char in query)
    try:
        with path.open("rb") as source:
            has_synthetic_page_markers = is_pdf and (
                source.read(16).removeprefix(b"\xef\xbb\xbf").startswith(b"\f[PAGE ")
            )
    except OSError:
        return [], "catalog_read_failed"
    # Reserve PDF previous context and the maximum expansion at both edges when
    # one visible VIN character becomes a complete label. Halo text is not shown.
    context_chars = MAX_EXCERPT_CHARS - (103 if is_pdf else 0) - 2 * (len("[VIN REDACTED]") - 1)
    after_chars = context_chars - 100 - len(query)
    window = rf".{{0,100}}?{literal}.{{0,{after_chars}}}"
    halo = rf".{{0,{_VIN_HALO_CHARS}}}"
    # Lazy left evidence retains the first hit and up to 100 visible characters
    # before it, including when the hit is less than 117 characters into a line.
    left_halo = rf".{{0,{_VIN_HALO_CHARS}}}?"
    if is_tsv:
        # A sheet name is repeated on every physical XLSX row. Match only the
        # article/data fields, retaining the sheet/row locator separately.
        expression = r"^([^\t]*\t[0-9]+\t).*?(" + left_halo + ")(" + window + ")(" + halo + ")"
        replacement = "${1}${2}" + _RG_LEFT_HALO_SEPARATOR + "${3}" + _RG_HALO_SEPARATOR + "${4}"
    elif has_synthetic_page_markers:
        # Extracted PDF pages have synthetic [PAGE N] lines. Exclude them in
        # ripgrep itself, before --max-count can hide a real catalog match.
        # Keep a leading character in contiguous evidence when it belongs to
        # the window or left halo; a discarded distant prefix is never prepended.
        expression = (
            rf"^(?:((?:[^\x0C].{{0,99}}?)??{literal}.{{0,{after_chars}}})({halo})"
            rf"|([^\x0C].{{0,{_VIN_HALO_CHARS - 1}}}?)({window})({halo})"
            rf"|[^\x0C].*?({left_halo})({window})({halo}))"
        )
        replacement = "${3}${6}" + _RG_LEFT_HALO_SEPARATOR + "${1}${4}${7}" + _RG_HALO_SEPARATOR + "${2}${5}${8}"
    else:
        # Legacy fixed-string search could cross invalid UTF-8 before a hit.
        expression = r"^(?-u:.)*?(" + left_halo + ")(" + window + ")(" + halo + ")"
        replacement = "${1}" + _RG_LEFT_HALO_SEPARATOR + "${2}" + _RG_HALO_SEPARATOR + "${3}"
    command = [
        *_RG_OPTIONS,
        "--line-number",
        "--no-filename",
        "--max-columns",
        "20000",
        "--max-columns-preview",
        "--max-count",
        str(limit),
        # Anchoring gives at most one bounded replacement per physical line.
        "--only-matching",
        "--replace",
        replacement + _RG_MATCH_TERMINATOR,
    ]
    command.extend(["-e", expression, "--", str(path)])
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=remaining,
            check=False,
        )
    except FileNotFoundError:
        return [], "ripgrep_unavailable"
    except subprocess.TimeoutExpired:
        return [], "search_timeout"
    except OSError:
        return [], "catalog_read_failed"
    if result.returncode not in {0, 1}:
        return [], "catalog_search_failed"
    matches: list[tuple[int, str]] = []
    for line in result.stdout.split("\n"):
        number, separator, content = line.partition(":")
        if separator and number.isdecimal():
            if not content.endswith(_RG_MATCH_TERMINATOR):
                return [], "catalog_excerpt_truncated"
            context, halo_separator, right_halo = content[:-1].rpartition(_RG_HALO_SEPARATOR)
            if not halo_separator or len(right_halo) > _VIN_HALO_CHARS:
                return [], "catalog_excerpt_truncated"
            prefix = ""
            if is_tsv:
                sheet, tab, rest = context.partition("\t")
                row, row_tab, context = rest.partition("\t")
                prefix = sheet + tab + row + row_tab
            left_halo, left_separator, window = context.partition(_RG_LEFT_HALO_SEPARATOR)
            if not left_separator or len(left_halo) > _VIN_HALO_CHARS:
                return [], "catalog_excerpt_truncated"
            matches.append((int(number), prefix + _redact_match_window(window, left_halo, right_halo)))
    return matches, None


def _pdf_previous_context(line: str) -> str:
    compact = " ".join(line.split())
    # Select the last 100 characters of the first 360 with both VIN boundaries intact.
    end = min(len(compact), MAX_EXCERPT_CHARS)
    return _redact_bounded_context(compact, max(0, end - 100), end, 100, keep_tail=True)


def _pdf_locators(path: Path, line_numbers: set[int], deadline: float) -> dict[int, tuple[int, str]]:
    locators: dict[int, tuple[int, str]] = {}
    if not line_numbers:
        return locators
    page = 1
    previous_line = previous_context = ""
    last_line = max(line_numbers)
    with path.open("r", encoding="utf-8-sig", errors="replace") as source:
        for line_number, raw in enumerate(source, 1):
            if line_number % 2048 == 0 and time.monotonic() >= deadline:
                raise TimeoutError
            breaks = raw.count("\f")
            marker = _PAGE_MARKER.search(raw) if breaks else None
            if marker:
                page = int(marker.group(1))
                previous_line = previous_context = ""
            if line_number in line_numbers:
                content = raw.strip()
                # The bounded rg result has a line number, not the original
                # match offset. Multiple text-bearing pages cannot be bound.
                if marker or "\f" not in content:
                    leading_breaks = 0 if marker else raw.count("\f", 0, raw.find(content))
                    if not leading_breaks and previous_line:
                        previous_context = _pdf_previous_context(previous_line)
                        previous_line = ""
                    locators[line_number] = (page + leading_breaks, "" if leading_breaks else previous_context)
            if line_number >= last_line:
                break
            if marker:
                continue
            if breaks:
                page += breaks
                previous_line = previous_context = ""
                raw = raw.rsplit("\f", 1)[-1]
            if not raw or raw.isspace():
                continue
            # Defer processing ordinary lines unless a hit uses them. Compact
            # longer lines immediately to bound the context kept across rows.
            if len(raw) <= _MAX_DEFERRED_PDF_LINE_CHARS:
                previous_line = raw
            else:
                previous_context = _pdf_previous_context(raw)
                previous_line = ""
    return locators


def _old_xlsx_locators(path: Path, line_numbers: set[int], deadline: float) -> dict[int, tuple[str, int]]:
    locators: dict[int, tuple[str, int]] = {}
    if not line_numbers:
        return locators
    sheet = ""
    row_number = 0
    last_line = max(line_numbers)
    with path.open("r", encoding="utf-8-sig", errors="replace") as source:
        for line_number, raw in enumerate(source, 1):
            if line_number % 2048 == 0 and time.monotonic() >= deadline:
                raise TimeoutError
            if raw.startswith("### "):
                sheet = raw[4:].strip()
                row_number = 0
            elif sheet:
                row_number += 1
            if line_number in line_numbers:
                locators[line_number] = (sheet, row_number)
            if line_number >= last_line:
                break
    return locators


def _excerpt(value: str, query: str) -> str:
    compact = " ".join(value.replace("\f", " ").split())
    position = compact.casefold().find(query.casefold())
    if len(compact) > MAX_EXCERPT_CHARS and position >= 0:
        start = max(0, position - 100)
        compact = compact[start : start + MAX_EXCERPT_CHARS]
    return _VIN.sub("[VIN REDACTED]", compact[:MAX_EXCERPT_CHARS])


def _metadata_text(entry: dict[str, Any], field: str, limit: int = 240) -> str:
    compact = " ".join(str(entry.get(field) or "").split())
    return _redact_bounded_context(compact, 0, min(len(compact), limit), limit)


def _result(
    entry: dict[str, Any],
    content: str,
    locator: dict[str, Any],
    *,
    query: str,
    previous: str = "",
    extraction_method: str | None = None,
) -> dict[str, Any]:
    context = f"{previous[-100:]} | {content}" if previous else content
    result = {
        "catalog_id": entry["catalog_id"],
        "brand": _metadata_text(entry, "brand"),
        "title": _metadata_text(entry, "title"),
        "edition": _metadata_text(entry, "edition"),
        "market_scope": _metadata_text(entry, "market_scope"),
        "product_scope": _metadata_text(entry, "product_scope") or _metadata_text(entry, "scope"),
        "format": _metadata_text(entry, "format", 16),
        "source_url": _source_url(entry.get("source_url")),
        "source_sha256": _metadata_text(entry, "sha256", 64),
        "text_extract_status": _metadata_text(entry, "text_extract_status", 64) or "unknown",
        "limits": _metadata_text(entry, "limits", 500),
        "locator": locator,
        "excerpt": _excerpt(context, query),
        "candidate_only": True,
        "fitment_status": "unverified_catalog_candidate",
    }
    if extraction_method is not None:
        result["extraction_method"] = extraction_method
        result["ocr_unverified"] = extraction_method == "ocr"
    return result


def _format_matches(
    entry: dict[str, Any],
    path: Path,
    matches: list[tuple[int, str]],
    query: str,
    deadline: float,
) -> tuple[list[dict[str, Any]], list[str]]:
    is_xlsx = str(entry.get("format") or "").lower() == "xlsx"
    line_numbers = {line for line, _ in matches}
    pdf_locators = _pdf_locators(path, line_numbers, deadline) if not is_xlsx else {}
    old_xlsx_locators = _old_xlsx_locators(path, line_numbers, deadline) if is_xlsx and path.suffix == ".txt" else {}
    raw_ocr_pages = entry.get("ocr_pages")
    ocr_pages = (
        {page for page in raw_ocr_pages if type(page) is int and page > 0} if isinstance(raw_ocr_pages, list) else set()
    )
    rows: list[dict[str, Any]] = []
    warnings: list[str] = []
    for line_number, content in matches:
        if is_xlsx and path.suffix == ".tsv":
            sheet, separator, rest = content.partition("\t")
            row_text, row_separator, fields = rest.partition("\t") if separator else ("", "", "")
            if not row_separator or not row_text.isdecimal():
                warnings.append("catalog_row_invalid")
                continue
            locator = {"sheet": sheet, "row": int(row_text)}
            snippet = fields
            previous = ""
            extraction_method = None
        elif is_xlsx:
            sheet, row_number = old_xlsx_locators.get(line_number, ("", 0))
            locator = {"sheet": sheet, "row": row_number}
            snippet = content
            previous = ""
            extraction_method = None
        else:
            if line_number not in pdf_locators:
                warnings.append("catalog_locator_unavailable")
                continue
            page, previous = pdf_locators[line_number]
            locator = {"page": page}
            snippet = content
            extraction_method = "ocr" if page in ocr_pages else "text"
        rows.append(
            _result(
                entry,
                snippet,
                locator,
                query=query,
                previous=previous,
                extraction_method=extraction_method,
            )
        )
    return rows, warnings


def search_offline_parts_catalogs(
    query: str,
    *,
    catalog_id: str | None = None,
    brand: str | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    """Search local extracted catalog text without promoting a hit to confirmed fitment."""
    if (
        not isinstance(query, str)
        or not 3 <= len(query.strip()) <= MAX_QUERY_CHARS
        or any(ord(character) < 32 for character in query)
    ):
        return {"ok": False, "error": "query_invalid", "results": []}
    if _VIN.search(query):
        return {"ok": False, "error": "vin_query_rejected", "results": []}
    if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        return {"ok": False, "error": "limit_invalid", "results": []}
    if catalog_id is not None and (not isinstance(catalog_id, str) or not _CATALOG_ID.fullmatch(catalog_id)):
        return {"ok": False, "error": "catalog_id_invalid", "results": []}
    if brand is not None and (not isinstance(brand, str) or len(brand) > 80 or _VIN.search(brand)):
        return {"ok": False, "error": "brand_invalid", "results": []}
    root = _catalog_root()
    if root is None:
        return {"ok": False, "error": "catalog_root_invalid", "results": []}
    entries, error = _load_entries(root)
    if error:
        return {"ok": False, "error": error, "results": []}
    selected = [
        entry
        for entry in entries
        if (catalog_id is None or entry["catalog_id"] == catalog_id)
        and (not brand or brand.casefold() in str(entry.get("brand") or "").casefold())
    ]
    if catalog_id is not None and not selected:
        return {"ok": False, "error": "catalog_not_found", "results": []}
    query = query.strip()
    deadline = time.monotonic() + MAX_SEARCH_SECONDS
    results: list[dict[str, Any]] = []
    skipped_catalog_ids: list[str] = []
    partially_extracted_catalog_ids: list[str] = []
    warnings: list[str] = []
    scanned_catalogs = 0
    scanned_bytes = 0
    result_limit_reached = False
    eligible = selected[:MAX_CATALOGS]
    misses: dict[Path, tuple[int, ...]] = {}
    for position, entry in enumerate(eligible):
        entry_id = str(entry["catalog_id"])
        # Common queries can fill the result limit from the first file alone.
        if position % _LITERAL_BATCH == 1:
            misses = _literal_misses(
                root, eligible[position : position + _LITERAL_BATCH], query, deadline, MAX_TOTAL_BYTES - scanned_bytes
            )
        if time.monotonic() >= deadline:
            warnings.append("search_timeout")
            skipped_catalog_ids.extend(str(row["catalog_id"]) for row in selected[position:])
            break
        candidate = _catalog_file(root, entry, MAX_TOTAL_BYTES - scanned_bytes)
        if isinstance(candidate, str):
            warnings.append(candidate)
            skipped_catalog_ids.append(entry_id)
            continue
        path, info = candidate
        matches: list[tuple[int, str]] = []
        if misses.get(path) != _file_stamp(info):
            matches, search_error = _rg_matches(
                path,
                query,
                limit - len(results),
                deadline,
                is_pdf=str(entry.get("format") or "").lower() == "pdf",
            )
            if search_error:
                warnings.append(search_error)
                skipped_catalog_ids.append(entry_id)
                continue
        scanned_catalogs += 1
        scanned_bytes += info.st_size
        extraction_status = str(entry.get("text_extract_status") or "")
        extraction_incomplete = extraction_status.startswith("partial_") or extraction_status in {"failed", "error"}
        if extraction_incomplete or entry.get("empty_pages"):
            partially_extracted_catalog_ids.append(entry_id)
            warnings.append("catalog_extraction_partial")
        if not matches:
            continue
        try:
            formatted, format_warnings = _format_matches(entry, path, matches, query, deadline)
        except (OSError, TimeoutError):
            warnings.append("catalog_locator_unavailable")
            skipped_catalog_ids.append(entry_id)
            continue
        warnings.extend(format_warnings)
        results.extend(formatted)
        if len(results) >= limit:
            result_limit_reached = True
            skipped_catalog_ids.extend(str(row["catalog_id"]) for row in selected[position + 1 :])
            break
    if len(selected) > MAX_CATALOGS and not result_limit_reached:
        warnings.append("catalog_count_limit")
        skipped_catalog_ids.extend(str(row["catalog_id"]) for row in selected[MAX_CATALOGS:])
    return {
        "ok": True,
        "schema": "offline_parts_catalog_search_v1",
        "candidate_only": True,
        "fitment_rule": "A catalog hit is a candidate; confirm vehicle, engine, market, dimensions and OEM/VIN applicability independently.",
        "selected_catalogs": len(selected),
        "scanned_catalogs": scanned_catalogs,
        "scanned_bytes": scanned_bytes,
        "result_limit_reached": result_limit_reached,
        "search_incomplete": bool(skipped_catalog_ids or warnings or result_limit_reached),
        "skipped_catalog_ids": list(dict.fromkeys(skipped_catalog_ids))[:MAX_CATALOGS],
        "skipped_catalog_count": len(set(skipped_catalog_ids)),
        "partially_extracted_catalog_ids": partially_extracted_catalog_ids,
        "warnings": list(dict.fromkeys(warnings)),
        "results": results[:limit],
    }
