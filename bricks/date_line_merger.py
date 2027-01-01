from __future__ import annotations

import re
from collections import OrderedDict
from typing import Any

# ==============================================================================
# DATE_LINE_MERGER v1.0 (Системный инвариант: 1 дата = 1 строка в хранилище)
# ==============================================================================

P = chr(124)


def _alt(words: list[str]) -> str:
    return "(?:" + P.join(words) + ")"


YEAR_HDR_RE = re.compile(r"^(?:\[\[)?(20\d{2})(?:\]\])?\s*$")
MONTH_HDR_RE = re.compile(
    r"^[ \t]+" + _alt([
        "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
        "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
    ]) + r"\s*$",
    flags=re.IGNORECASE,
)
SUMMARY_LINE_RE = re.compile(r"^[ \t]*📊\s*Итог\s+за\s+")
STORAGE_DATED_LINE_RE = re.compile(
    r"^([ \t]*)(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?\s*[-–:]?\s+(.+)$"
)

SKIP_MERGE_STEMS = {
    "зарплата на пзго",
    "пенсион",
    "бенз",
    "финансовый учет",
    "ежемесячный контроль движения средств",
    "требуется сделать в машине",
    "долг",
    "фссп",
    "проверка зарплаты",
}


def should_merge_dates_for_stem(stem: str) -> bool:
    low = (stem or "").strip().lower()
    if not low or low in SKIP_MERGE_STEMS:
        return False
    if any(k in low for k in ("движение финансов", "расходы в ", "неделя с ", "план на ", "харада", "handoff")):
        return False
    if re.match(r"^\d{2}\.\d{2}\.\d{4}$", low):
        return False
    return True


def _strip_links(s: str) -> str:
    t = re.sub(r"\[\[[^\]" + P + r"]+" + re.escape(P) + r"([^\]]+)\]\]", r"\1", s or "")
    return re.sub(r"\[\[([^\]]+)\]\]", r"\1", t)


def _norm_tokens(s: str) -> set[str]:
    stop = {"сегодня", "также", "чтобы", "после", "перед", "около", "более", "менее", "были", "было", "была", "этот", "этой"}
    return {w for w in re.findall(r"[а-яёa-z0-9]{4,}", _strip_links(s).lower()) if w not in stop}


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<!\d\.)(?<!руб\.)(?<!коп\.)(?<!тыс\.)(?<!млн\.)(?<!г\.)(?<!ул\.)(?<!ст\.)(?<!им\.)(?<!р\.)(?<=[.!?])\s+", (text or "").strip())
    return [p.strip() for p in parts if p.strip()]


def _merge_fragments_smart(fragments: list[str]) -> str:
    if len(fragments) == 1:
        return fragments[0].strip()

    kept_sents: list[str] = []
    for frag in fragments:
        for sent in _split_sentences(frag):
            s_toks = _norm_tokens(sent)
            s_clean = _strip_links(sent).lower()
            is_dup = False
            replace_idx = -1

            for idx, ex in enumerate(kept_sents):
                ex_clean = _strip_links(ex).lower()
                if s_clean == ex_clean or s_clean in ex_clean:
                    is_dup = True
                    break
                if ex_clean in s_clean:
                    replace_idx = idx
                    break
                ex_toks = _norm_tokens(ex)
                if s_toks and ex_toks:
                    inter = len(s_toks.intersection(ex_toks))
                    min_len = min(len(s_toks), len(ex_toks))
                    if min_len >= 3 and (inter / min_len) >= 0.60:
                        if len(sent) > len(ex) + 12:
                            replace_idx = idx
                        else:
                            is_dup = True
                        break

            if replace_idx != -1:
                kept_sents[replace_idx] = sent
            elif not is_dup:
                kept_sents.append(sent)

    if not kept_sents:
        return fragments[0].strip()

    out_parts: list[str] = []
    for i, s in enumerate(kept_sents):
        s_clean = s.strip()
        if not s_clean:
            continue
        if i > 0 and out_parts:
            prev = out_parts[-1]
            if prev[-1] not in ".!?;":
                out_parts[-1] = prev + "."
            if s_clean[0].isalpha() and s_clean[0].islower():
                s_clean = s_clean[0].upper() + s_clean[1:]
        out_parts.append(s_clean)

    return " ".join(out_parts)


def consolidate_same_date_lines(raw_text: str, stem: str = "") -> tuple[str, int]:
    if not raw_text or (stem and not should_merge_dates_for_stem(stem)):
        return raw_text, 0

    nl = "\r\n" if "\r\n" in raw_text else "\n"
    lines = raw_text.splitlines()
    out_lines: list[str] = []
    collapsed_total = 0

    in_fm = False
    in_code = False
    block_dates: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def _flush_block() -> None:
        nonlocal collapsed_total
        if not block_dates:
            return
        for d_str, info in block_dates.items():
            frags = info["fragments"]
            if len(frags) > 1:
                collapsed_total += (len(frags) - 1)
                merged_body = _merge_fragments_smart(frags)
            else:
                merged_body = frags[0]
            out_lines.append(f"{info['indent']}[[{d_str}]] {merged_body}")
        block_dates.clear()

    for idx, ln in enumerate(lines):
        st = ln.strip()
        if idx == 0 and st == "---":
            in_fm = True
            out_lines.append(ln)
            continue
        if in_fm:
            out_lines.append(ln)
            if st == "---":
                in_fm = False
            continue
        if st.startswith("```"):
            _flush_block()
            in_code = not in_code
            out_lines.append(ln)
            continue
        if in_code:
            out_lines.append(ln)
            continue

        if not st or st.startswith("#") or st == "---" or YEAR_HDR_RE.match(st) or MONTH_HDR_RE.match(ln) or SUMMARY_LINE_RE.match(ln):
            _flush_block()
            out_lines.append(ln)
            continue

        m = STORAGE_DATED_LINE_RE.match(ln)
        if m:
            ind, d_str, body = m.group(1), m.group(2), m.group(3).strip()
            if d_str not in block_dates:
                block_dates[d_str] = {"indent": ind, "fragments": [body]}
            else:
                block_dates[d_str]["fragments"].append(body)
            continue

        _flush_block()
        out_lines.append(ln)

    _flush_block()
    new_text = nl.join(out_lines) + (nl if raw_text.endswith(("\n", "\r\n")) else "")
    return new_text, collapsed_total