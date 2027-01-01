from __future__ import annotations

import re
import struct
from datetime import date, datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field

from bricks.audio_ai import call_gemini_structured, create_gemini_client
from bricks.entity_linker import _surname_base
from bricks.local_db import search_offline
from lego_core import (
    PASSWORD_FILE_RE,
    Config,
    FullVaultIndex,
    _ru_stem_sig,
    log,
    norm_key,
    redact_passwords_only,
    split_frontmatter,
)

NO_INFO_REPLY = "🤷🏼‍♀️Информации нет."

QUERY_INTENT_RE = re.compile(
    r"^\s*(?:(?:вывед[иь]|найд[иь]|покаж[иь]|скаж[иь]|дай|подскаж[иь]|пришл[иь]|скинь|сообщ[иь])\s+"
    r"(?:мне\s+)?(?:адрес|телефон|номер|контакт\w*|данн\w*|информац\w*|почт\w*|инн|сведен\w*|досье)|"
    r"(?:какой|какая|какие|где\s+живет|где\s+находит\w*)\s+(?:адрес|телефон|номер|контакт\w*|квартир\w*)|"
    r"(?:адрес|телефон|номер\s+телефона|контакты|данные\s+(?:о|об|по)|информация\s+(?:о|об|по)|кто\s+так(?:ой|ая))\b)",
    flags=re.IGNORECASE,
)
REFLECTION_OVERRIDE_RE = re.compile(
    r"\b(?:сегодня\s+я|запланируй|напомни|выполнил|поставить\s+на\s+контроль|отложить|пробег\s+\d)\b",
    flags=re.IGNORECASE,
)

DIMINUTIVES_MAP = {
    "тема": "артем",
    "темы": "артем",
    "теме": "артем",
    "тему": "артем",
    "артема": "артем",
    "коля": "николай",
    "коли": "николай",
    "коле": "николай",
    "николая": "николай",
    "саша": "александр",
    "саши": "александр",
    "саше": "александр",
    "маша": "мария",
    "маши": "мария",
    "маше": "мария",
    "сева": "всеволод",
    "севы": "всеволод",
    "дима": "дмитрий",
    "димы": "дмитрий",
    "вова": "владимир",
    "вовы": "владимир",
    "сережа": "сергей",
    "сережи": "сергей",
    "леша": "алексей",
    "леши": "алексей",
    "женя": "евгений",
    "олега": "олег",
    "олегу": "олег",
}

QUERY_STOP_WORDS = {
    "выведи", "вывести", "найди", "найти", "покажи", "скажи", "дай", "подскажи", "пришли",
    "адрес", "квартиры", "квартира", "дома", "телефон", "телефона", "номер", "контакты",
    "контакт", "данные", "информация", "информацию", "сведения", "про", "об", "обо", "по",
    "для", "мне", "где", "какой", "какая", "какие", "кто", "такой", "такая", "городе", "город",
}

FNAME_DT_PATTERNS = (
    re.compile(r"(?:photo|img|vid|pxl|screenshot)?[_\-\s]?(20\d{2})[-_](\d{2})[-_](\d{2})[_\-\sT](\d{2})[-_:](\d{2})(?:[-_:](\d{2}))?", flags=re.IGNORECASE),
    re.compile(r"(?:IMG|PXL|VID|WP|WA)?[_\-\s]?(20\d{2})(\d{2})(\d{2})[_\-\s](\d{2})(\d{2})(\d{2})?", flags=re.IGNORECASE),
    re.compile(r"\b(\d{2})\.(\d{2})\.(20\d{2})\b"),
    re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b"),
)
EXIF_DT_RE = re.compile(rb"(20\d{2}):(\d{2}):(\d{2})\s+(\d{2}):(\d{2}):(\d{2})")


class VaultQueryAnswer(BaseModel):
    found: bool = Field(
        description="True ТОЛЬКО если запрашиваемые конкретные сведения буквально содержатся в переданных заметках Obsidian; иначе False"
    )
    answer_text: str = Field(
        description="Точный лаконичный ответ строго по фактам из заметок без вводных слов. Если просили только телефон - выведи только телефон(ы); если только адрес - только адрес; если данные о персонаже - полные сведения (ФИО, дата рождения, адрес, телефон, почта, связи, деятельность). Запрещено выдумывать отсутствующие данные."
    )


def is_text_lookup_query(text: str) -> bool:
    s = (text or "").strip()
    if not s or len(s) > 220 or s.startswith("/"):
        return False
    if REFLECTION_OVERRIDE_RE.search(s):
        return False
    return bool(QUERY_INTENT_RE.search(s))


def _parse_exif_datetime_bytes(raw_bytes: bytes) -> tuple[date, str] | None:
    if not raw_bytes or len(raw_bytes) < 20:
        return None
    # Быстрый и надежный разбор APP1 EXIF заголовка JPEG без внешних зависимостей
    if raw_bytes[:2] == b"\xff\xd8":
        pos = 2
        limit = min(len(raw_bytes), 131072)
        while pos + 4 < limit:
            if raw_bytes[pos] != 0xFF:
                break
            marker = raw_bytes[pos + 1]
            if marker == 0xDA:  # Start of Scan
                break
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                pos += 2
                continue
            seg_len = struct.unpack(">H", raw_bytes[pos + 2 : pos + 4])[0]
            seg_data = raw_bytes[pos + 4 : pos + 2 + seg_len]
            if marker == 0xE1 and seg_data.startswith(b"Exif\x00\x00"):
                matches = EXIF_DT_RE.findall(seg_data)
                if matches:
                    # В EXIF DateTimeOriginal обычно идет вторым (после DateTime изменения), берем самую раннюю валидную дату
                    parsed_dts: list[tuple[date, str]] = []
                    for y, mo, d, hh, mm, _ in matches:
                        try:
                            dt_v = date(int(y), int(mo), int(d))
                            if date(2015, 1, 1) <= dt_v <= date.today():
                                parsed_dts.append((dt_v, f"{int(hh):02d}:{int(mm):02d}"))
                        except ValueError:
                            continue
                    if parsed_dts:
                        parsed_dts.sort(key=lambda x: (x[0], x[1]))
                        return parsed_dts[0]
            pos += 2 + seg_len
    return None


def extract_photo_capture_dt(
    filename: str = "",
    raw_bytes: bytes | None = None,
    fallback_ts: int | None = None,
) -> tuple[date | None, str, str]:
    """Извлекает дату/время снимка: 1) EXIF JPEG, 2) имя файла (photo_2026-11-29_17-25-37.jpg), 3) timestamp Telegram."""
    today = date.today()
    if raw_bytes:
        ex = _parse_exif_datetime_bytes(raw_bytes)
        if ex is not None:
            return ex[0], ex[1], "EXIF"

    fname = Path(filename or "").name
    if fname:
        for idx, rx in enumerate(FNAME_DT_PATTERNS):
            m = rx.search(fname)
            if not m:
                continue
            try:
                if idx in (0, 1):
                    dt_v = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                    hhmm = f"{int(m.group(4)):02d}:{int(m.group(5)):02d}"
                elif idx == 2:
                    dt_v = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
                    hhmm = ""
                else:
                    dt_v = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                    hhmm = ""
                if date(2015, 1, 1) <= dt_v <= today:
                    return dt_v, hhmm, "имя файла"
            except ValueError:
                continue

    if fallback_ts:
        loc = datetime.fromtimestamp(int(fallback_ts), tz=timezone.utc).astimezone()
        dt_v = min(loc.date(), today)
        return dt_v, loc.strftime("%H:%M"), "Telegram"

    return None, "", ""


def _build_query_terms(query: str) -> tuple[set[str], set[str]]:
    raw_words = [norm_key(w) for w in re.findall(r"[А-Яа-яЁёA-Za-z0-9-]+", query or "") if len(w) >= 2]
    key_words: set[str] = set()
    stems: set[str] = set()
    for w in raw_words:
        if w in QUERY_STOP_WORDS:
            continue
        key_words.add(w)
        if w in DIMINUTIVES_MAP:
            key_words.add(DIMINUTIVES_MAP[w])
        sb = _surname_base(w)
        if len(sb) >= 4:
            key_words.add(sb)
        for st in _ru_stem_sig(w):
            if len(st) >= 3:
                stems.add(st)
        if w in DIMINUTIVES_MAP:
            for st in _ru_stem_sig(DIMINUTIVES_MAP[w]):
                if len(st) >= 3:
                    stems.add(st)
    return key_words, stems


def _search_candidate_notes(cfg: Config, vindex: FullVaultIndex, query: str, limit: int = 8) -> list[tuple[float, Path, str]]:
    key_words, stems = _build_query_terms(query)
    if not key_words and not stems:
        return []

    scored: list[tuple[float, Path, str]] = []
    seen_res: set[Path] = set()
    today = date.today()

    # 1. Поиск по всем регулярным заметкам (приоритет - имя файла, алиасы, папка Связи, вхождение в текст)
    for mtime, md in vindex.regular_notes:
        if PASSWORD_FILE_RE.search(md.stem):
            continue
        nk = norm_key(md.stem)
        stem_stems = {st for st in _ru_stem_sig(md.stem) if len(st) >= 3}
        alias_stems = set()
        for al in vindex.aliases_by_stem.get(md.stem, ()):
            alias_stems.update(st for st in _ru_stem_sig(al) if len(st) >= 3)

        title_score = 0.0
        for kw in key_words:
            if kw == nk:
                title_score += 25.0
            elif len(kw) >= 4 and (kw in nk or nk.startswith(kw)):
                title_score += 14.0
        title_score += len(stems & (stem_stems | alias_stems)) * 9.0

        in_contacts = any(p.lower() in ("связи", "контакты", "люди") for p in md.parts)
        if in_contacts and title_score > 0:
            title_score += 5.0

        body = ""
        body_score = 0.0
        if title_score > 0 or in_contacts or md.stat().st_size <= 60000:
            try:
                raw = md.read_text(encoding="utf-8-sig", errors="ignore")
            except OSError:
                continue
            body = redact_passwords_only(split_frontmatter(raw)[1]).strip()
            if body:
                b_low = norm_key(body)
                for kw in key_words:
                    if len(kw) >= 4 and kw in b_low:
                        body_score += 6.0
                if body_score > 0 and re.search(r"\+7|8\s*9\d{2}|ул\.|д\.\s*\d|кв\.?\s*\d|@|\bг\.р\.", body, flags=re.IGNORECASE):
                    body_score += 4.0

        total = title_score + body_score
        if total >= 8.0 and body:
            seen_res.add(md.resolve())
            scored.append((total, md, body[:4500]))

    # 2. Если по регулярным заметкам сильных совпадений мало, проверяем прошедшие дневники (<= сегодня)
    if len([s for s in scored if s[0] >= 16.0]) < 2:
        for d, md in sorted(((dd, pp) for dd, pp in vindex.dated_notes.items() if dd <= today), key=lambda x: x[0], reverse=True)[:180]:
            if md.resolve() in seen_res or not md.exists():
                continue
            try:
                raw = md.read_text(encoding="utf-8-sig", errors="ignore")
            except OSError:
                continue
            body = redact_passwords_only(split_frontmatter(raw)[1])
            b_low = norm_key(body)
            hits = [kw for kw in key_words if len(kw) >= 4 and kw in b_low]
            if not hits:
                continue
            matched_lines = [ln.strip() for ln in body.splitlines() if ln.strip() and any(h in norm_key(ln) for h in hits)]
            if matched_lines:
                sc = len(hits) * 5.0 + (3.0 if any(re.search(r"\+7|89\d|ул\.|кв\.|адрес|тел", x, flags=re.IGNORECASE) for x in matched_lines) else 0.0)
                scored.append((sc, md, "\n".join(matched_lines[:12])[:2500]))

    try:
        for hit in search_offline(query, limit=limit):
            rel_p = str(hit.get("rel_path") or "").strip()
            if not rel_p:
                continue
            cand_p = cfg.vault_root / rel_p
            if not cand_p.exists() or cand_p.resolve() in seen_res or PASSWORD_FILE_RE.search(cand_p.stem):
                continue
            try:
                raw_f = cand_p.read_text(encoding="utf-8-sig", errors="ignore")
                body_f = redact_passwords_only(split_frontmatter(raw_f)[1]).strip()
            except OSError:
                continue
            if body_f:
                seen_res.add(cand_p.resolve())
                scored.append((12.0, cand_p, body_f[:4500]))
    except Exception:
        pass

    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[:limit]


def answer_vault_query(cfg: Config, vindex: FullVaultIndex, query: str) -> str:
    q = (query or "").strip()
    if not q:
        return NO_INFO_REPLY

    candidates = _search_candidate_notes(cfg, vindex, q, limit=8)
    if not candidates:
        log.info("[VAULT_QUERY] По запросу '%s' заметок не найдено.", q[:80])
        return NO_INFO_REPLY

    blocks: list[str] = []
    total_len = 0
    for sc, path, snippet in candidates:
        rel = str(path.relative_to(cfg.vault_root)).replace("\\", "/")
        blk = f"=== Заметка: {rel} (score={sc:.1f}) ===\n{snippet}"
        if total_len + len(blk) > 24000 and blocks:
            break
        blocks.append(blk)
        total_len += len(blk)

    sys_prompt = (
        "Ты - точный справочный поиск по личной базе знаний Obsidian владельца.\n"
        "Твоя задача: найти в переданных заметках ровно ту информацию, которую запросил владелец.\n"
        "Жесткие правила JSON VaultQueryAnswer:\n"
        "1. Если запрошен ТОЛЬКО адрес - выведи ТОЛЬКО адрес в точном виде из заметки (без лишних слов).\n"
        "2. Если запрошен ТОЛЬКО телефон - выведи ТОЛЬКО номер(а) телефона в точном виде из заметки.\n"
        "3. Если запрошены общие данные о персонаже - выведи полную точную карточку персонажа (ФИО, дата рождения, адрес, телефон, почта, связи, деятельность) из заметки.\n"
        "4. ЗАПРЕЩЕНО выдумывать или домысливать любые цифры, адреса или факты. Если нужных данных в переданных заметках НЕТ - ставь found=False и пустой answer_text."
    )
    user_msg = f"Запрос владельца: {q}\n\nНайденные заметки базы:\n\n" + "\n\n".join(blocks)

    gemini = create_gemini_client(cfg)
    out = call_gemini_structured(gemini, cfg, sys_prompt, [user_msg], VaultQueryAnswer)
    ans = (out.answer_text or "").strip()
    if not out.found or not ans:
        return NO_INFO_REPLY
    return ans