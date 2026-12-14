"""Cập nhật file localize theo localizeText.skill, gửi Discord, rồi commit Lang-XX.json.

So khớp localizeTextEN và kiểm tra param, thẻ màu, maxParagraph nằm ở đây.
Chỗ ngắt câu cho có nghĩa nằm ở localizeText.skill và do model quyết.
"""

from __future__ import annotations

import copy
import csv
import io
import json
import os
import re
import subprocess
import sys
import urllib.error
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from check_wbs import (
    GeminiHTTPError,
    SheetLink,
    access_token_from_env,
    call_gemini,
    current_commit_message,
    fetch_sheet_docs,
    gemini_model_order,
    parse_sheet_url,
    post_discord,
    repo_root,
    require_gemini,
    write_summary,
)

LOCALIZE_HELP = (
    "Commit [localize-XX] cần URL Google Sheet sau nhãn localize:.\n"
    "Ví dụ: [localize-pt] localize: "
    "https://docs.google.com/spreadsheets/d/.../edit#gid=0\n"
    "Commit phải kèm một file JSON gốc."
)
LOCALIZE_MARKER = re.compile(
    r"\[localize-([A-Za-z]{2,8}(?:-[A-Za-z0-9]{2,8})?)\]",
    re.IGNORECASE,
)
LOCALIZE_URL = re.compile(
    r"(?i)(?<![A-Za-z0-9])localize\s*[:=]\s*"
    r"(https://docs\.google\.com/spreadsheets/d/[A-Za-z0-9_-]+[^\s]*)"
)
OUTPUT_JSON = re.compile(
    r"^Lang-[a-z]{2,8}(?:-[a-z0-9]{2,8})?\.json$",
    re.IGNORECASE,
)
SKIP_JSON = {"package.json", "package-lock.json", "tsconfig.json"}
BREAK_MARK = re.compile(
    r"\\n|\n|\r|xuống hàng|xuống dòng|ngắt dòng|line\s*break|newline",
    re.IGNORECASE,
)
PARAM = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
COLOR_PARAM = re.compile(
    r"(<[^>\n]+>)\s*\{([A-Za-z_][A-Za-z0-9_]*)\}\s*(</[^>\n]+>)"
)
COLOR_TAG = re.compile(r"</?[^>\n]+>")
UNSPACED = re.compile(r"[\u0E00-\u0E7F\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
PROSE_BREAK = re.compile(
    r"xuống hàng|xuống dòng|ngắt dòng|line\s*break|newline",
    re.IGNORECASE,
)
TOKEN = re.compile(
    r"<[^>\n]+>\s*\{[A-Za-z_][A-Za-z0-9_]*\}\s*</[^>\n]+>"
    r"|\{[A-Za-z_][A-Za-z0-9_]*\}"
    r"|\S+"
)
NOTE_TOKENS = (
    "ghi chú",
    "ghi chu",
    "xuống hàng",
    "xuống dòng",
    "ngắt dòng",
    "line break",
    "newline",
    "linebreak",
    "note",
)
SYSTEM_PROMPT_LOCALIZE = (
    "Bạn cập nhật text localize. Tuân thủ đúng localizeText.skill trong phần người dùng. "
    "Chỉ trả về một JSON object theo đúng dạng được yêu cầu. "
    "Không markdown, không giải thích. "
    "Không thêm key. Không đổi tên param so với source. "
    "Không chép câu hướng dẫn xuống hàng vào text."
)


@dataclass(frozen=True)
class LocalizeRequest:
    lang: str
    link: SheetLink | None
    error: str


@dataclass(frozen=True)
class SheetRow:
    line: int
    en: str
    translation: str
    note: str
    sheet: str = ""


@dataclass
class MatchResult:
    jobs: list[dict]
    blanks: list[str]
    conflicts: list[str]
    missed: list[str]
    unused: list[str]


def parse_localize_message(message: str) -> LocalizeRequest:
    markers = list(LOCALIZE_MARKER.finditer(message))
    if not markers:
        return LocalizeRequest("", None, "")
    lang = markers[0].group(1).lower()
    if len(markers) > 1:
        return LocalizeRequest(lang, None, "Commit có hơn một lệnh [localize-XX].")
    urls = list(LOCALIZE_URL.finditer(message))
    if not urls:
        return LocalizeRequest(lang, None, LOCALIZE_HELP)
    if len(urls) > 1:
        return LocalizeRequest(lang, None, "Nhãn localize: chỉ được một URL.")
    try:
        link = parse_sheet_url(urls[0].group(1))
    except ValueError as exc:
        return LocalizeRequest(lang, None, str(exc))
    return LocalizeRequest(lang, link, "")


def output_filename(lang: str) -> str:
    return f"Lang-{lang.upper()}.json"


def write_github_output(values: dict[str, str]) -> None:
    text = "".join(f"{key}={value}\n" for key, value in values.items())
    path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not path:
        sys.stdout.write(text)
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(text)


def write_gate(message: str) -> LocalizeRequest:
    request = parse_localize_message(message)
    write_github_output(
        {
            "run": "true" if request.lang else "false",
            "lang": request.lang,
        }
    )
    if not request.lang and os.environ.get("GITHUB_STEP_SUMMARY", "").strip():
        write_summary("Commit mới nhất không chứa [localize-XX]. Bỏ qua localize.")
    return request


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\\n", "\n")


def source_lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def norm_match(text: str) -> str:
    cleaned = normalize_newlines(text).replace("\u00a0", " ")
    lines = [" ".join(part.split()) for part in cleaned.split("\n")]
    return "\n".join(lines).strip()


def norm_flat(text: str) -> str:
    return " ".join(norm_match(text).replace("\n", " ").split())


def soften_plural(text: str) -> str:
    return re.sub(r"([A-Za-z]{8,})s(?![A-Za-z])", r"\1", text)


def match_key(text: str, *, flat: bool = True, drop_params: bool = False) -> str:
    """Chỉ so nội dung. Bỏ thẻ màu, mọi khoảng trắng và dấu cuối câu."""
    plain = COLOR_TAG.sub("", text)
    slotted = PARAM.sub("" if drop_params else "{}", plain)
    slotted = soften_plural(slotted)
    slotted = re.sub(r"[.!?…]+", "", slotted)
    return re.sub(r"\s+", "", slotted).lower()


def norm_header(cell: str) -> str:
    return re.sub(r"[^a-z0-9]", "", cell.strip().lower())


def max_paragraph(text: str) -> int:
    lines = source_lines(text)
    return max((len(line) for line in lines), default=0)


def specifies_line_break(translation: str, note: str) -> bool:
    return bool(BREAK_MARK.search(translation) or BREAK_MARK.search(note))


def one_line(text: str) -> str:
    return normalize_newlines(text).replace("\n", "\\n")


def show_path(path: tuple[str, ...] | list[str] | None) -> str:
    if not path:
        return "?"
    return ".".join(path)


def choose_source(paths: list[str]) -> tuple[str, str]:
    picked: list[str] = []
    for path in paths:
        name = Path(path).name
        if not name.lower().endswith(".json"):
            continue
        if name.lower() in SKIP_JSON or OUTPUT_JSON.match(name):
            continue
        picked.append(path)
    if not picked:
        return "", (
            "Commit không có file JSON gốc. "
            "Hãy đẩy một file .json gốc trong cùng commit [localize-XX]."
        )
    lang_like = [path for path in picked if Path(path).name.lower().startswith("lang")]
    pool = lang_like or picked
    if len(pool) > 1:
        listed = ", ".join(f"`{path}`" for path in pool)
        return "", f"Commit có hơn một file JSON gốc: {listed}. Chỉ để một file."
    return pool[0], ""


def files_changed_in_head(root: Path) -> list[str]:
    try:
        result = subprocess.run(
            [
                "git",
                "--no-pager",
                "show",
                "--first-parent",
                "--name-status",
                "--pretty=format:",
                "--diff-filter=AMR",
                "HEAD",
            ],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        raise RuntimeError(detail or "Không đọc được danh sách file của commit.") from None
    paths: list[str] = []
    for line in result.stdout.splitlines():
        parts = [part.strip() for part in line.split("\t") if part.strip()]
        if len(parts) >= 2 and parts[0][:1] in {"A", "M", "R"}:
            paths.append(parts[-1])
    return paths


def is_note_header(cell: str) -> bool:
    raw = cell.strip().lower()
    return any(token in raw for token in NOTE_TOKENS)


def cell_at(row: list[str], index: int) -> str:
    if index < 0 or index >= len(row):
        return ""
    return row[index].strip()


EN_HEADERS = {"localizetexten", "en", "eng", "english", "tienganh"}


def header_norms(headers: list[str]) -> list[str]:
    return [norm_header(cell) for cell in headers]


def english_column(headers: list[str]) -> int:
    norms = header_norms(headers)
    for name in ("localizetexten", "en", "eng", "english", "tienganh"):
        if name in norms:
            return norms.index(name)
    return -1


def language_column(headers: list[str], lang: str) -> int:
    norms = header_norms(headers)
    compact = re.sub(r"[^a-z0-9]", "", lang.lower())
    preferred = f"localizetext{compact}"
    if preferred in norms:
        return norms.index(preferred)
    if compact and compact not in EN_HEADERS and compact in norms:
        return norms.index(compact)
    return -1


def sheet_preview(rows: list[list[str]]) -> str:
    lines: list[str] = []
    for index, row in enumerate(rows[:4]):
        cells = [cell.strip() for cell in row if cell.strip()][:12]
        if cells:
            lines.append(f"dòng {index + 1}: " + " | ".join(cells))
    return "\n".join(lines) if lines else "(sheet trống)"


def parse_table(rows: list[list[str]], lang: str, sheet: str = "") -> list[SheetRow]:
    header_index = -1
    en_idx = -1
    for index, row in enumerate(rows):
        found = english_column(row)
        if found >= 0:
            header_index = index
            en_idx = found
            break
    if header_index < 0:
        raise ValueError(
            "Sheet không có cột localizeTextEN hoặc EN.\n" + sheet_preview(rows)
        )
    header = rows[header_index]
    lang_idx = language_column(header, lang)
    if lang_idx < 0 or lang_idx == en_idx:
        found = ", ".join(cell.strip() for cell in header if cell.strip()) or "(trống)"
        compact = re.sub(r"[^a-z0-9]", "", lang.lower())
        raise ValueError(
            f"Sheet không có cột localizeText{compact.upper()}. Header đọc được: {found}."
        )
    span = 1
    note_source = header
    if header_index + 1 < len(rows) and norm_header(cell_at(rows[header_index + 1], en_idx)) == "text":
        span = 2
        note_source = rows[header_index + 1]
    note_indexes = [
        index
        for index, cell in enumerate(note_source)
        if index not in {en_idx, lang_idx} and is_note_header(cell)
    ]
    parsed: list[SheetRow] = []
    for index, row in enumerate(rows):
        if index < header_index + span:
            continue
        en = cell_at(row, en_idx)
        if not en or norm_header(en) in EN_HEADERS or norm_header(en) == "text":
            continue
        notes = [cell_at(row, note_index) for note_index in note_indexes]
        note = "\n".join(part for part in notes if part)
        parsed.append(SheetRow(index + 1, en, cell_at(row, lang_idx), note, sheet))
    return parsed


def walk_strings(node, path: tuple[str, ...] = ()):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from walk_strings(value, path + (str(key),))
        return
    if isinstance(node, list):
        for index, value in enumerate(node):
            yield from walk_strings(value, path + (str(index),))
        return
    if isinstance(node, str):
        yield path, node


def assign(root, path: tuple[str, ...], text: str) -> None:
    current = root
    for key in path[:-1]:
        current = current[int(key)] if isinstance(current, list) else current[key]
    last = path[-1]
    if isinstance(current, list):
        current[int(last)] = text
        return
    current[last] = text


def _group(rows: list[SheetRow], key_fn) -> dict[str, list[SheetRow]]:
    grouped: dict[str, list[SheetRow]] = {}
    for row in rows:
        grouped.setdefault(key_fn(row.en), []).append(row)
    return grouped


def _row_id(row: SheetRow) -> tuple[str, int]:
    return (row.sheet, row.line)


def _use(rows: list[SheetRow], used: set[tuple[str, int]]) -> SheetRow | None:
    translations = {norm_match(row.translation) for row in rows}
    for row in rows:
        used.add(_row_id(row))
    if len(translations) > 1:
        return None
    return rows[0]


def match_rows(tree: dict, table: list[SheetRow]) -> MatchResult:
    by_exact = _group(table, lambda en: match_key(en, flat=False))
    by_flat = _group(table, lambda en: match_key(en, flat=True))
    jobs: list[dict] = []
    blanks: list[str] = []
    conflicts: list[str] = []
    missed: list[str] = []
    used: set[tuple[str, int]] = set()
    for path, source in walk_strings(tree):
        label = show_path(path)
        exact = by_exact.get(match_key(source, flat=False), [])
        found = exact or by_flat.get(match_key(source, flat=True), [])
        if not found:
            missed.append(label)
            continue
        chosen = _use(found, used)
        if chosen is None:
            conflicts.append(label)
            continue
        if not chosen.translation.strip():
            blanks.append(label)
            continue
        jobs.append(
            {
                "path": list(path),
                "source": source,
                "sheetEn": normalize_newlines(chosen.en),
                "translation": normalize_newlines(chosen.translation),
                "note": normalize_newlines(chosen.note),
                "maxParagraph": max_paragraph(source),
                "lineLengths": [len(line) for line in source_lines(source)],
                "specifiesLineBreak": specifies_line_break(chosen.translation, chosen.note),
            }
        )
    unused = [
        (
            f"{row.sheet} dòng {row.line}: {one_line(row.en)[:80]}"
            if row.sheet
            else f"dòng {row.line}: {one_line(row.en)[:80]}"
        )
        for row in table
        if _row_id(row) not in used
    ]
    return MatchResult(jobs, blanks, conflicts, missed, unused)


def match_strings(tree: dict, rows: list[list[str]], lang: str) -> MatchResult:
    return match_rows(tree, parse_table(rows, lang))


def collect_sheet_rows(
    grids: list[tuple[str, list[list[str]]]], lang: str
) -> tuple[list[SheetRow], list[str]]:
    table: list[SheetRow] = []
    skipped: list[str] = []
    parsed_any = False
    for name, rows in grids:
        try:
            parsed = parse_table(rows, lang, name)
        except ValueError:
            skipped.append(name)
            continue
        parsed_any = True
        table.extend(parsed)
    if not parsed_any:
        listed = ", ".join(skipped) if skipped else "(không có tab)"
        raise ValueError(f"Không có tab nào có cột tiếng Anh và cột {lang}. Đã bỏ qua: {listed}.")
    return table, skipped


def line_violates(line: str, max_len: int) -> bool:
    if max_len <= 0 or len(line) <= max_len:
        return False
    stripped = line.strip()
    if " " in stripped:
        return True
    return bool(UNSPACED.search(stripped))


def _param_list(source: str) -> str:
    names = PARAM.findall(source)
    if not names:
        return "không có"
    return ", ".join("{" + name + "}" for name in names)


def validate_translation(source: str, text: str, max_len: int, label: str = "") -> list[str]:
    prefix = f"{label}: " if label else ""
    errors: list[str] = []
    if source.strip() and not text.strip():
        return [f"{prefix}bản dịch trống"]
    if Counter(PARAM.findall(source)) != Counter(PARAM.findall(text)):
        errors.append(f"{prefix}param phải giữ đúng token của file gốc ({_param_list(source)})")
    if Counter(COLOR_PARAM.findall(source)) != Counter(COLOR_PARAM.findall(text)):
        errors.append(f"{prefix}thẻ màu bọc param không khớp file gốc")
    for line in text.split("\n"):
        if line_violates(line, max_len):
            errors.append(f"{prefix}dòng dài {len(line)} vượt maxParagraph {max_len}")
            break
    return errors


def parse_model_json(text: str) -> dict:
    cleaned = text.strip()
    if not cleaned:
        raise RuntimeError("Gemini trả nội dung rỗng.")
    fence = re.search(r"```(?:json)?\s*(.*?)```", cleaned, re.IGNORECASE | re.DOTALL)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        if start < 0:
            raise RuntimeError("Gemini không trả JSON.") from None
        try:
            data, _end = json.JSONDecoder().raw_decode(cleaned[start:])
        except json.JSONDecodeError as exc:
            raise RuntimeError("Gemini không trả JSON.") from exc
    if not isinstance(data, dict):
        raise RuntimeError("Gemini không trả object JSON.")
    return data


def as_path(value) -> tuple[str, ...] | None:
    if isinstance(value, str):
        parts = [part for part in value.split(".") if part]
        return tuple(parts) if parts else None
    if isinstance(value, list) and value and all(isinstance(part, str) for part in value):
        return tuple(value)
    return None


def iter_items(data: dict) -> list:
    items = data.get("items")
    if isinstance(items, list):
        return items
    if data and all(isinstance(value, str) for value in data.values()):
        return [{"path": key, "text": value} for key, value in data.items()]
    raise RuntimeError("JSON thiếu mảng items.")


def index_items(jobs: list[dict], data: dict) -> tuple[dict[tuple[str, ...], str], list[str]]:
    expected = {tuple(job["path"]): job for job in jobs}
    found: dict[tuple[str, ...], str] = {}
    errors: list[str] = []
    try:
        raw_items = iter_items(data)
    except RuntimeError as exc:
        return {}, [str(exc)]
    for item in raw_items:
        if not isinstance(item, dict):
            errors.append("Một phần tử items không phải object.")
            continue
        path = as_path(item.get("path"))
        label = show_path(path)
        if path not in expected:
            errors.append(f"path lạ: {label}")
            continue
        text = item.get("text")
        if not isinstance(text, str):
            errors.append(f"{label}: text không phải chuỗi")
            continue
        found[path] = normalize_newlines(text)
    for path, job in expected.items():
        label = show_path(path)
        if path not in found:
            errors.append(f"thiếu {label}")
            continue
        errors.extend(
            validate_translation(job["source"], found[path], int(job["maxParagraph"]), label)
        )
    return found, errors


def checked_mapping(jobs: list[dict], data: dict) -> dict[tuple[str, ...], str]:
    found, errors = index_items(jobs, data)
    if errors:
        raise ValueError("\n".join(errors))
    return found


def tokenize(text: str) -> list[str]:
    return TOKEN.findall(text.replace("\n", " "))


def align_params(translation: str, source: str) -> str | None:
    source_params = PARAM.findall(source)
    trans_params = PARAM.findall(translation)
    if Counter(source_params) == Counter(trans_params):
        return translation
    if len(trans_params) != len(source_params):
        return None
    parts: list[str] = []
    last = 0
    for index, match in enumerate(PARAM.finditer(translation)):
        parts.append(translation[last : match.start()])
        parts.append("{" + source_params[index] + "}")
        last = match.end()
    parts.append(translation[last:])
    return "".join(parts)


def restore_colors(text: str, source: str) -> str:
    for open_tag, name, close_tag in COLOR_PARAM.findall(source):
        bare = "{" + name + "}"
        wrapped = re.compile(
            re.escape(open_tag) + r"\s*" + re.escape(bare) + r"\s*" + re.escape(close_tag)
        )
        if wrapped.search(text):
            continue
        if bare in text:
            text = text.replace(bare, open_tag + bare + close_tag, 1)
    return text


def breaks_from_original(translation: str, source: str) -> str:
    tokens = tokenize(translation)
    orig = source_lines(source)
    if len(orig) <= 1 or len(tokens) <= 1:
        return " ".join(tokens)
    weights = [max(len(line), 1) for line in orig]
    remaining = len(tokens)
    remaining_weight = sum(weights)
    counts: list[int] = []
    for index, weight in enumerate(weights):
        left = len(weights) - index
        if index == len(weights) - 1:
            counts.append(remaining)
            break
        share = max(1, round(remaining * weight / remaining_weight))
        share = min(share, remaining - (left - 1))
        share = max(share, 0)
        counts.append(share)
        remaining -= share
        remaining_weight -= weight
    lines: list[str] = []
    cursor = 0
    for count in counts:
        chunk = tokens[cursor : cursor + count]
        cursor += count
        if chunk:
            lines.append(" ".join(chunk))
    return "\n".join(lines)


def reflow_to_max(text: str, max_len: int) -> str:
    tokens = tokenize(text)
    if not tokens or max_len <= 0:
        return " ".join(tokens)
    lines: list[str] = []
    current = tokens[0]
    for token in tokens[1:]:
        if len(current) + 1 + len(token) <= max_len:
            current = f"{current} {token}"
            continue
        lines.append(current)
        current = token
    lines.append(current)
    return "\n".join(lines)


def prose_break(translation: str, note: str) -> bool:
    if "\n" in normalize_newlines(translation) or "\\n" in translation:
        return False
    return bool(PROSE_BREAK.search(translation) or PROSE_BREAK.search(note))


def draft_translation(source: str, translation: str, note: str) -> tuple[str | None, bool]:
    """Xếp bản dịch theo luật cơ học. needs_model khi còn phải chọn nghĩa hoặc param."""
    normalized = normalize_newlines(translation)
    aligned = align_params(normalized, source)
    if aligned is None:
        return None, True
    aligned = restore_colors(aligned, source)
    if "\n" in normalized:
        seeded = aligned
    else:
        seeded = breaks_from_original(aligned, source)
    max_len = max_paragraph(source)
    reflowed = False
    if any(line_violates(line, max_len) for line in seeded.split("\n")):
        seeded = reflow_to_max(seeded, max_len)
        reflowed = True
    if validate_translation(source, seeded, max_len):
        return None, True
    if reflowed or prose_break(translation, note):
        return seeded, True
    return seeded, False


def resolve_jobs(jobs: list[dict]) -> tuple[dict[tuple[str, ...], str], list[dict]]:
    ready: dict[tuple[str, ...], str] = {}
    pending: list[dict] = []
    for job in jobs:
        text, needs_model = draft_translation(job["source"], job["translation"], job["note"])
        if not needs_model and text is not None:
            ready[tuple(job["path"])] = text
            continue
        pending_job = dict(job)
        if text:
            pending_job["draft"] = text
        pending.append(pending_job)
    return ready, pending


def build_prompt(skill: str, lang: str, jobs: list[dict]) -> str:
    payload = json.dumps(jobs, ensure_ascii=False, indent=2)
    return (
        "# localizeText.skill\n\n"
        f"{skill.strip()}\n\n"
        f"# Ngôn ngữ đích\n\n{lang}\n\n"
        "# Các chuỗi cần thay\n\n"
        "maxParagraph và lineLengths đã tính từ file gốc. "
        "specifiesLineBreak = true khi ô dịch hoặc ghi chú có xuống hàng. "
        "Nếu có draft, đó là bản đã xếp sẵn: chỉ sửa chỗ ngắt cho có nghĩa hoặc chỗ đặt param. "
        "Không làm dòng nào dài hơn maxParagraph.\n\n"
        f"{payload}\n\n"
        "Trả về đúng một JSON object, không markdown, theo dạng:\n"
        '{"items":[{"path":["KEY"],"text":"..."}]}\n'
        "path là mảng, trùng từng việc ở trên. Trong JSON, xuống hàng ghi bằng \\n."
    )


def call_models(api_key: str, prompt: str) -> dict:
    errors: list[str] = []
    for model in gemini_model_order():
        text = ""
        try:
            text = call_gemini(api_key, model, prompt, SYSTEM_PROMPT_LOCALIZE)
        except GeminiHTTPError as exc:
            errors.append(f"{model}: {exc}")
            if not exc.retryable:
                raise
            continue
        except urllib.error.URLError as exc:
            errors.append(f"{model}: không kết nối được ({exc.reason})")
            continue
        try:
            return parse_model_json(text)
        except (RuntimeError, ValueError) as exc:
            snippet = " ".join(text.split())[:180]
            errors.append(f"{model}: {exc} {snippet}")
    raise RuntimeError("Gemini không trả JSON dùng được. " + "; ".join(errors))


def complete_translations(api_key: str, skill: str, lang: str, jobs: list[dict]):
    prompt = build_prompt(skill, lang, jobs)
    feedback = ""
    last_error = "Gemini không trả bản dịch hợp lệ."
    for _attempt in range(2):
        full = prompt
        if feedback:
            full += (
                "\n\n# Lần trước không đạt\n"
                f"{feedback}\n"
                "Sửa và trả lại JSON đầy đủ của mọi path."
            )
        try:
            data = call_models(api_key, full)
            return checked_mapping(jobs, data)
        except GeminiHTTPError:
            raise
        except (RuntimeError, ValueError) as exc:
            feedback = str(exc)
            last_error = feedback
    raise RuntimeError("Bản dịch không đạt luật localizeText.skill.\n" + last_error)


def apply_translations(tree: dict, mapping: dict[tuple[str, ...], str]) -> dict:
    clone = copy.deepcopy(tree)
    for path, text in mapping.items():
        assign(clone, path, text)
    return clone


def _clip(lines: list[str], limit: int) -> list[str]:
    if len(lines) <= limit:
        return lines
    extra = len(lines) - limit
    return lines[:limit] + [f"... còn {extra} mục."]


def render_report(
    source_name: str,
    output_name: str,
    sheet_title: str,
    sheet_url: str,
    updates: list[tuple[str, str]],
    result: MatchResult,
    notice: str = "",
) -> str:
    lines = [
        f"File gốc: `{source_name}`",
        f"File kết quả: `{output_name}`",
    ]
    if sheet_title:
        lines.append(f"Sheet: {sheet_title}")
    if sheet_url:
        lines.append(sheet_url)
    if notice:
        lines.append(notice)
    lines.extend(["", f"Đã cập nhật {len(updates)} chuỗi.", "", "### Đoạn văn bản", ""])
    if not updates:
        lines.append("Không có chuỗi nào được thay.")
    for path, text in updates:
        lines.append(path)
        lines.append(one_line(text))
        lines.append("")
    if result.blanks:
        lines.extend(["### Ô dịch trống", ""])
        lines.extend(f"- {path}: giữ nguyên file gốc" for path in _clip(result.blanks, 30))
        lines.append("")
    if result.conflicts:
        lines.extend(["### localizeTextEN trùng nhưng dịch khác nhau", ""])
        lines.extend(f"- {path}: giữ nguyên file gốc" for path in _clip(result.conflicts, 30))
        lines.append("")
    if result.missed:
        lines.extend(
            [
                "### Giữ nguyên",
                "",
                f"{len(result.missed)} chuỗi không thấy localizeTextEN trùng.",
            ]
        )
        lines.extend(f"- {path}" for path in _clip(result.missed, 15))
        lines.append("")
    if result.unused:
        lines.extend(["### Sheet không khớp file", ""])
        lines.extend(f"- {item}" for item in _clip(result.unused, 30))
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def publish_localize(lang: str, body: str) -> None:
    report = f"[Localize - {lang}]\n\n{body.strip()}\n"
    print(report, file=sys.stderr)
    if os.environ.get("GITHUB_STEP_SUMMARY", "").strip():
        write_summary(report)
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook:
        raise RuntimeError("Thiếu secret DISCORD_WEBHOOK_URL. Không gửi Discord.")
    post_discord(webhook, report)


def read_localize_skill(root: Path) -> str:
    path = root / "localizeText.skill"
    if not path.is_file():
        raise FileNotFoundError("Thiếu localizeText.skill ở thư mục gốc của repo.")
    skill = path.read_text(encoding="utf-8-sig").strip()
    if not skill:
        raise FileNotFoundError("localizeText.skill đang trống.")
    return skill


def load_tree(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"File gốc không phải JSON. {exc}") from None
    if not isinstance(data, dict):
        raise ValueError("File gốc phải là object JSON.")
    return data


def sheet_notice(title: str, truncated: bool) -> str:
    parts: list[str] = []
    if truncated:
        parts.append("Sheet đã bị cắt vì quá dài. Chỉ xử lý phần đọc được.")
    if title and "localize" not in title.lower():
        parts.append(f"Tên file Google là `{title}`.")
    return " ".join(parts)


def grids_from_bundle(bundle) -> tuple[list[tuple[str, list[list[str]]]], bool]:
    grids: list[tuple[str, list[list[str]]]] = []
    truncated = False
    for doc in bundle.docs:
        truncated = truncated or doc.truncated
        grids.append((doc.name, list(csv.reader(io.StringIO(doc.text)))))
    return grids, truncated


def _git(root: Path, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )


def _git_error(result: subprocess.CompletedProcess[str], fallback: str) -> RuntimeError:
    detail = (result.stderr or result.stdout or "").strip()
    return RuntimeError(detail or fallback)


def commit_and_push(root: Path, rel: str) -> None:
    if os.environ.get("LOCALIZE_PUSH", "").strip().lower() != "true":
        return
    parts = Path(rel).parts
    if not rel or rel.startswith("/") or ".." in parts or rel.startswith("-"):
        raise RuntimeError("Đường dẫn file kết quả không hợp lệ.")
    ref = os.environ.get("GITHUB_REF_NAME", "").strip()
    if (
        not ref
        or ref.startswith("-")
        or ".." in ref.split("/")
        or not re.fullmatch(r"[A-Za-z0-9._/-]+", ref)
    ):
        raise RuntimeError("GITHUB_REF_NAME không hợp lệ.")
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    added = _git(root, ["git", "add", "--", rel], env)
    if added.returncode != 0:
        raise _git_error(added, "git add thất bại.")
    diff = _git(root, ["git", "diff", "--cached", "--quiet", "--", rel], env)
    if diff.returncode == 0:
        return
    if diff.returncode != 1:
        raise _git_error(diff, "git diff thất bại.")
    committed = _git(
        root,
        [
            "git",
            "-c",
            "user.name=github-actions[bot]",
            "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit",
            "-m",
            f"localize: {Path(rel).name}",
            "--",
            rel,
        ],
        env,
    )
    if committed.returncode != 0:
        raise _git_error(committed, "git commit thất bại.")
    pushed = _git(root, ["git", "push", "origin", f"HEAD:{ref}"], env)
    if pushed.returncode != 0:
        raise _git_error(pushed, "git push thất bại.")


def execute(request: LocalizeRequest) -> int:
    lang = request.lang
    if request.error or request.link is None:
        publish_localize(lang, request.error or LOCALIZE_HELP)
        return 1
    root = repo_root()
    source_rel, source_error = choose_source(files_changed_in_head(root))
    if source_error:
        publish_localize(lang, source_error)
        return 1
    source_path = root / source_rel
    if not source_path.is_file():
        raise FileNotFoundError(f"Không thấy file `{source_rel}` trong commit.")
    tree = load_tree(source_path)
    skill = read_localize_skill(root)
    bundle = fetch_sheet_docs(access_token_from_env(), request.link, "localize", all_tabs=True)
    grids, truncated = grids_from_bundle(bundle)
    table, skipped = collect_sheet_rows(grids, lang)
    result = match_rows(tree, table)
    output_path = source_path.with_name(output_filename(lang))
    output_rel = output_path.relative_to(root).as_posix()
    notice = sheet_notice(bundle.spreadsheet_title, truncated)
    read_tabs = [name for name, _rows in grids if name not in skipped]
    if read_tabs:
        notice = f"{notice} Đã đọc tab: {', '.join(read_tabs)}.".strip()
    if skipped:
        notice = f"{notice} Bỏ qua tab không có cột EN/{lang}: {', '.join(skipped)}.".strip()
    if not result.jobs:
        publish_localize(
            lang,
            render_report(
                source_rel,
                output_rel,
                bundle.spreadsheet_title,
                request.link.url,
                [],
                result,
                notice,
            ),
        )
        return 1
    ready, pending = resolve_jobs(result.jobs)
    mapping = dict(ready)
    if pending:
        try:
            mapping.update(complete_translations(require_gemini(), skill, lang, pending))
        except Exception as exc:
            for job in pending:
                draft = job.get("draft")
                path = tuple(job["path"])
                if not isinstance(draft, str) or validate_translation(
                    job["source"], draft, int(job["maxParagraph"]), show_path(path)
                ):
                    raise
                mapping[path] = draft
            notice = (
                f"{notice} Model không trả được bản ngắt câu, đã dùng bản xếp theo maxParagraph."
            ).strip()
            print(f"Dùng bản xếp cục bộ vì model lỗi: {exc}", file=sys.stderr)
    updated = apply_translations(tree, mapping)
    report = render_report(
        source_rel,
        output_rel,
        bundle.spreadsheet_title,
        request.link.url,
        [(show_path(path), text) for path, text in mapping.items()],
        result,
        notice,
    )
    output_path.write_text(
        json.dumps(updated, ensure_ascii=False, indent=4) + "\n",
        encoding="utf-8",
    )
    try:
        commit_and_push(root, output_rel)
    except Exception as exc:
        publish_localize(lang, report + f"\n\nCommit thất bại: {exc}")
        return 1
    print(f"LOCALIZE_FILE={output_rel}")
    publish_localize(lang, report)
    return 0


def run() -> int:
    request = parse_localize_message(current_commit_message())
    if not request.lang:
        if os.environ.get("GITHUB_ACTIONS", "").lower() != "true":
            print(LOCALIZE_HELP, file=sys.stderr)
        return 0
    try:
        return execute(request)
    except Exception as exc:
        message = f"Localize thất bại: {exc}"
        print(message, file=sys.stderr)
        try:
            publish_localize(request.lang, message)
        except Exception as publish_error:
            print(f"Không gửi được webhook: {publish_error}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if "--gate" in args:
            write_gate(current_commit_message())
            return 0
        return run()
    except Exception as exc:
        print(f"Localize thất bại: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
