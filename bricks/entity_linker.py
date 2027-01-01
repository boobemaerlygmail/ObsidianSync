import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from bricks.prompt_loader import PromptBundle
from lego_core import (
    CALENDAR_LINK_RE,
    PASSWORD_FILE_RE,
    FullVaultIndex,
    _ru_stem_sig,
    _ru_stem_word,
    norm_key,
    split_frontmatter,
)

PROTECTED_SPAN_RE = re.compile(
    r"(```[\s\S]*?```|`[^`\n]+`|\[\[[^\]]+\]\]|\[[^\]]+\]\([^)]+\)|https?://\S+|"
    r"\b[\w.-]+\.(?:pdf|md|py|json|yaml|yml|txt|docx|xlsx|jpg|jpeg|png|webp|mp3|ogg|wav|mp4)\b|"
    r"(?:~|[A-Za-z]:)?(?:[/\\][\w.-]+){2,}/?|"
    r"\b(?:макс|мин|руб|коп|тыс|млн|млрд|ст|ч|п|пп|г|гг|д|кв|ул|пр|пер|обл|тел|см|мм|км|кг|шт|стр|др)\.(?=\s|$|[,;)\]])|"
    r"\b\d{2}\.\d{2}\.\d{4}\b)",
    flags=re.IGNORECASE,
)
TOKEN_RE = re.compile(r"[А-Яа-яЁёA-Za-z0-9]+(?:-[А-Яа-яЁёA-Za-z0-9]+)*|[^А-Яа-яЁёA-Za-z0-9]+")
WORD_RE = re.compile(r"^[А-Яа-яЁёA-Za-z0-9]+(?:-[А-Яа-яЁёA-Za-z0-9]+)*$")

SURNAME_NOTE_RE = re.compile(r"^[А-ЯЁ][а-яё]{2,}(?:ов|ев|ин|ын|ова|ева|ина|ский|цкий|ская|цкая|их|ых)$")
SURNAME_CASE_ENDS = ("ыми", "ими", "ого", "его", "ому", "ему", "ым", "им", "ом", "ем", "ой", "ей", "ых", "их", "а", "у", "е", "ы", "и", "ю")

GENERIC_STOP_WORDS = {
    "итоги", "мысли", "задачи", "задача", "планы", "план", "цели", "цель", "сдвиг",
    "фокус", "вечер", "утро", "ночь", "сегодня", "завтра", "вчера", "неделя", "месяц",
    "год", "день", "время", "работа", "место", "человек", "люди", "система", "проект",
    "процесс", "вариант", "способ", "данные", "сведения", "информация", "документ",
    "файл", "ссылка", "текст", "слово", "список", "пункт", "часть", "этап", "шаг",
    "итог", "факт", "причина", "решение", "действие", "проверка", "анализ", "отчет",
    "журнал", "победа", "инсайт", "напоминание", "без названия", "заметка", "раздел",
    "вопрос", "ответ", "результат", "идея", "дело", "дела", "тема", "статус", "уровень",
    "формат", "режим", "период", "контекст", "момент", "случай", "вывод", "оценка",
    "контроль", "порядок", "правило", "норма", "срок", "сроки", "сумма",
    "число", "номер", "адрес", "город", "улица", "страна", "мир", "жизнь", "сила",
    "путь", "рост", "база", "связь", "связи", "память", "мысль", "опыт", "знания",
    "решения судов", "решение суда", "жалоба", "заявление", "постановление",
}
STOP_STEMS = {_ru_stem_word(norm_key(w)) for w in GENERIC_STOP_WORDS if " " not in w}
CAR_SYNONYM_STEMS = {"машин", "автомобил"}
HOMONYM_LOWER_BLOCK = {"банки", "банку", "банок", "банками", "окна", "окно", "окон", "окне", "макс"}
NON_LINKABLE_ADVERBS = {
    "почти", "очень", "всегда", "никогда", "потом", "после", "перед", "через", "между",
    "более", "менее", "много", "мало", "долго", "быстро", "рано", "поздно", "сразу",
    "снова", "опять", "теперь", "здесь", "туда", "сюда", "куда", "откуда", "пока",
    "также", "тоже", "просто", "только", "даже", "может", "нужно", "надо", "можно",
}


def _is_surname_or_contact_note(stem: str, md_path: Path | None) -> bool:
    s = stem.strip()
    if " " in s or "-" in s:
        return False
    if SURNAME_NOTE_RE.match(s):
        return True
    if md_path is not None and any(part.lower() == "связи" for part in md_path.parts):
        return True
    return False


def _surname_base(word: str) -> str:
    """Снимает только падежное окончание фамилии, СОХРАНЯЯ фамильный суффикс -ов/-ев/-ин (Иванов != Иван)."""
    w = norm_key(word)
    if len(w) <= 4:
        return w
    for end in SURNAME_CASE_ENDS:
        if w.endswith(end) and len(w) - len(end) >= 4:
            cand = w[: -len(end)]
            if cand.endswith(("ов", "ев", "ин", "ын", "ск", "цк", "их", "ых")):
                return cand
    return w


def _is_url_bookmark_note(md_path: Path) -> bool:
    try:
        if md_path.stat().st_size > 900:
            return False
        raw = md_path.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return False
    _, body = split_frontmatter(raw)
    non_empty = [ln.strip() for ln in body.splitlines() if ln.strip()]
    if not non_empty:
        return False
    if re.search(r"[А-Яа-яЁё]", md_path.stem):
        return False
    return non_empty[0].lower().startswith(("http://", "https://")) and len(non_empty) <= 4


@dataclass(frozen=True)
class DisambigRule:
    label: str
    canonical: str | None
    label_stems: tuple[str, ...]
    kw_stems: frozenset[str]



IP_NUMBER_LINK_RE = re.compile(r"(?:№\s*)?\d{3,8}[/-]\d{2}[/-]\d{4,6}[-–](?:ИП|СД)\b", flags=re.IGNORECASE)
IP_PROTECT_SPAN_RE = re.compile(r"(```[\s\S]*?```|`[^`\n]+`|\[\[[^\]]+\]\]|https?://\S+)")

class EntityLinker:
    def __init__(self, vindex: FullVaultIndex, prompts: PromptBundle | None = None):
        self.vindex = vindex
        self.prompts = prompts
        self.rules: list[DisambigRule] = []
        self.ambiguous_single_stems: set[str] = set()
        self.rules_by_single_stem: dict[str, list[DisambigRule]] = defaultdict(list)
        self.rules_by_pair_set: dict[frozenset[str], str] = {}
        self.unique_abbr: dict[str, str] = {}
        self.unique_surnames: dict[str, str] = {}
        self.unique_firstnames: dict[str, str] = {}
        self.unique_phrases: dict[tuple[str, ...], str] = {}
        self.ip_cards: dict[str, str] = {}
        self.exact_single_proper: dict[str, str] = {}
        self._build_maps()

        self._build_ip_cards_index()

    def _build_ip_cards_index(self) -> None:
        for _, md_p in self.vindex.regular_notes:
            st_name = md_p.stem.strip()
            m = IP_NUMBER_LINK_RE.search(st_name)
            if not m:
                continue
            canon_key = re.sub(r"^(?:№\s*)", "", m.group(0).strip().upper())
            canon_key = re.sub(r"[/\\–—]", "-", canon_key)
            self.ip_cards.setdefault(canon_key, st_name)

    def _link_ip_numbers(self, text: str) -> str:
        if not text or not self.ip_cards:
            return text
        parts = IP_PROTECT_SPAN_RE.split(text)
        def _repl(m: re.Match) -> str:
            raw = m.group(0)
            key = re.sub(r"^(?:№\s*)", "", raw.strip().upper())
            key = re.sub(r"[/\\–—]", "-", key)
            stem = self.ip_cards.get(key)
            if not stem:
                return raw
            return f"[[{stem}]]" if raw.strip() == stem else f"[[{stem}|{raw}]]"
        for i in range(0, len(parts), 2):
            if parts[i]:
                parts[i] = IP_NUMBER_LINK_RE.sub(_repl, parts[i])
        return "".join(parts)
    def _resolve_rule_target(self, label: str) -> str | None:
        nk = norm_key(label.split("/")[-1])
        if nk in self.vindex.blacklist:
            return None
        direct = self.vindex.stem_by_norm.get(nk) or self.vindex.alias_to_stem.get(nk)
        if direct and norm_key(direct) not in self.vindex.blacklist:
            return direct
        sig = _ru_stem_sig(label.split("/")[-1])
        cands = [c for c in (self.vindex.stem_sig_to_stems.get(sig) or []) if norm_key(c) not in self.vindex.blacklist]
        if len(cands) == 1:
            return cands[0]
        if len(sig) == 2:
            want_set = frozenset(sig)
            matches: list[str] = []
            for s_sig, stems in self.vindex.stem_sig_to_stems.items():
                if len(s_sig) == 2 and frozenset(s_sig) == want_set:
                    for st in stems:
                        if norm_key(st) not in self.vindex.blacklist and st not in matches:
                            matches.append(st)
            if len(matches) == 1:
                return matches[0]
        return None

    def _build_maps(self) -> None:
        raw_rules = (self.prompts.disambiguation_rules if self.prompts else []) or []
        token_rule_hits: dict[str, int] = defaultdict(int)

        for line in raw_rules:
            if "|" not in line:
                continue
            left, right = line.split("|", 1)
            label = left.strip().strip("[]")
            if not label:
                continue
            kws = [k.strip() for k in re.split(r"[,;/]+", right) if k.strip()]
            kw_stems: set[str] = set()
            for kw in kws:
                for st in _ru_stem_sig(kw):
                    if len(st) >= 3:
                        kw_stems.add(st)
            l_sig = _ru_stem_sig(label.split("/")[-1])
            canonical = self._resolve_rule_target(label)
            rule = DisambigRule(label=label, canonical=canonical, label_stems=l_sig, kw_stems=frozenset(kw_stems))
            self.rules.append(rule)
            for st in set(l_sig):
                if len(st) >= 3:
                    token_rule_hits[st] += 1
                    self.rules_by_single_stem[st].append(rule)
            if canonical and len(l_sig) == 2:
                self.rules_by_pair_set[frozenset(l_sig)] = canonical

        for st, cnt in token_rule_hits.items():
            if cnt >= 2:
                self.ambiguous_single_stems.add(st)

        phrase_cands: dict[tuple[str, ...], set[str]] = defaultdict(set)
        abbr_cands: dict[str, set[str]] = defaultdict(set)
        surname_cands: dict[str, set[str]] = defaultdict(set)
        firstname_cands: dict[str, set[str]] = defaultdict(set)

        def register_candidate(surface_label: str, canonical: str, md_path: Path | None) -> None:
            nk = norm_key(surface_label)
            if not nk or nk in self.vindex.blacklist or norm_key(canonical) in self.vindex.blacklist:
                return
            if PASSWORD_FILE_RE.search(surface_label) or PASSWORD_FILE_RE.search(canonical):
                return
            if CALENDAR_LINK_RE.match(surface_label) or len(surface_label) > 42:
                return
            if nk in GENERIC_STOP_WORDS:
                return
            words = [w for w in re.split(r"[^А-Яа-яЁёA-Za-z0-9]+", surface_label.strip()) if w]
            if not (1 <= len(words) <= 4):
                return

            # Фамилии (-ов/-ев/-ин/-ский) и контакты из Связи\ идут строго в отдельный точный регистр (не режем -ов/-ев!)
            if len(words) == 1 and _is_surname_or_contact_note(surface_label, md_path):
                if SURNAME_NOTE_RE.match(surface_label.strip()):
                    s_base = _surname_base(surface_label)
                    if s_base and s_base not in self.ambiguous_single_stems and _ru_stem_word(s_base) not in self.ambiguous_single_stems:
                        surname_cands[s_base].add(canonical)
                else:
                    f_st = _ru_stem_word(norm_key(surface_label))
                    if f_st and len(f_st) >= 3 and f_st not in STOP_STEMS and f_st not in self.ambiguous_single_stems:
                        firstname_cands[f_st].add(canonical)
                return

            if len(words) == 1:
                w = words[0]
                if w.isupper() and len(w) >= 3:
                    abbr_cands[norm_key(w)].add(canonical)
                elif len(w) < 4:
                    return
            sig = _ru_stem_sig(surface_label)
            if not sig:
                return
            if len(sig) == 1 and (sig[0] in STOP_STEMS or sig[0] in self.ambiguous_single_stems):
                return
            phrase_cands[sig].add(canonical)

        for _, md in self.vindex.regular_notes:
            if _is_url_bookmark_note(md):
                continue
            stem = md.stem
            register_candidate(stem, stem, md)
            for alias in self.vindex.aliases_by_stem.get(stem, ()):
                register_candidate(alias, stem, md)

        for ak, cset in abbr_cands.items():
            if len(cset) == 1:
                self.unique_abbr[ak] = next(iter(cset))
            else:
                exact_abbr = self.vindex.stem_by_norm.get(ak)
                if exact_abbr and exact_abbr in cset:
                    self.unique_abbr[ak] = exact_abbr
        for _, md_p in self.vindex.regular_notes:
            st_name = md_p.stem.strip()
            if " " not in st_name and len(st_name) >= 4 and st_name[0].isupper() and norm_key(st_name) not in self.vindex.blacklist:
                if norm_key(st_name) not in STOP_STEMS:
                    self.exact_single_proper.setdefault(norm_key(st_name), st_name)
        pzgo_stem = self.vindex.stem_by_norm.get("пзго")
        if pzgo_stem and norm_key(pzgo_stem) not in self.vindex.blacklist:
            self.unique_abbr["пзго"] = pzgo_stem
        car_stem = self.vindex.stem_by_norm.get("машин")
        if car_stem and norm_key(car_stem) not in self.vindex.blacklist:
            for cs in CAR_SYNONYM_STEMS:
                self.unique_phrases[(cs,)] = car_stem

        for sb, cset in surname_cands.items():
            if len(cset) == 1:
                self.unique_surnames[sb] = next(iter(cset))
        for fs, cset in firstname_cands.items():
            if len(cset) == 1:
                self.unique_firstnames[fs] = next(iter(cset))

        for sig, cset in phrase_cands.items():
            if len(cset) == 1:
                self.unique_phrases[sig] = next(iter(cset))
            elif len(sig) == 1:
                self.ambiguous_single_stems.add(sig[0])

    def _disambiguate(self, stem: str, context_stems: set[str]) -> str | None:
        cands = self.rules_by_single_stem.get(stem) or []
        if not cands:
            return None
        scored: list[tuple[int, DisambigRule]] = []
        for rule in cands:
            score = len(rule.kw_stems & context_stems)
            scored.append((score, rule))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        if not scored or scored[0][0] <= 0:
            return None
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            return None
        return scored[0][1].canonical

    def _make_link(self, canonical: str, surface: str) -> str:
        real_path = self.vindex.path_by_norm.get(norm_key(canonical))
        if not real_path or not real_path.exists():
            return surface
        if norm_key(canonical) in self.vindex.blacklist:
            return surface
        return f"[[{canonical}]]" if surface == canonical else f"[[{canonical}|{surface}]]"

    def _link_plain_segment(self, seg: str, context_stems: set[str]) -> str:
        tokens = TOKEN_RE.findall(seg)
        if not tokens:
            return seg
        word_positions = [i for i, tok in enumerate(tokens) if WORD_RE.match(tok)]
        out: list[str] = []
        pos_idx = 0
        tok_idx = 0

        while tok_idx < len(tokens):
            if pos_idx >= len(word_positions) or tok_idx < word_positions[pos_idx]:
                out.append(tokens[tok_idx])
                tok_idx += 1
                continue

            matched = False
            for span in (4, 3, 2):
                if pos_idx + span > len(word_positions):
                    continue
                i_start = word_positions[pos_idx]
                i_end = word_positions[pos_idx + span - 1]
                ok_sep = True
                for k in range(i_start + 1, i_end):
                    if k not in word_positions and not re.fullmatch(r"[ \t-]+", tokens[k]):
                        ok_sep = False
                        break
                if not ok_sep:
                    continue
                surface = "".join(tokens[i_start : i_end + 1])
                sig = _ru_stem_sig(surface)
                canonical = self.unique_phrases.get(sig)
                if not canonical and len(sig) == 2:
                    canonical = self.rules_by_pair_set.get(frozenset(sig))
                if canonical:
                    out.append(self._make_link(canonical, surface))
                    tok_idx = i_end + 1
                    pos_idx += span
                    matched = True
                    break

            if matched:
                continue

            word = tokens[tok_idx]
            sig = _ru_stem_sig(word)
            canonical = None
            if len(sig) >= 2:
                canonical = self.unique_phrases.get(sig) or self.rules_by_pair_set.get(frozenset(sig))
            elif len(sig) == 1:
                st = sig[0]
                nk_w = norm_key(word)
                # PRIORITY_EXACT_PROPER: точное совпадение с заглавной буквы (например Аккора) выше ambiguous
                if word[0].isupper() and nk_w in self.exact_single_proper and nk_w not in NON_LINKABLE_ADVERBS:
                    canon_ex = self.exact_single_proper[nk_w]
                    out.append(f'[[{canon_ex}]]' if word == canon_ex else f'[[{canon_ex}|{word}]]')
                    tok_idx += 1
                    pos_idx += 1
                    continue
                if (nk_w in NON_LINKABLE_ADVERBS and not word.isupper()) or (word.islower() and nk_w in HOMONYM_LOWER_BLOCK):
                    out.append(word)
                    tok_idx += 1
                    pos_idx += 1
                    continue
                if (word.isupper() or nk_w == "пзго") and nk_w in self.unique_abbr:
                    canonical = self.unique_abbr[nk_w]
                elif st in CAR_SYNONYM_STEMS and (st,) in self.unique_phrases:
                    canonical = self.unique_phrases[(st,)]
                elif st in self.ambiguous_single_stems:
                    canonical = self._disambiguate(st, context_stems)
                elif word[0].isupper() and _surname_base(word) in self.unique_surnames:
                    # Строгий матч фамилии ТОЛЬКО с заглавной буквы и с сохранением -ов/-ев/-ин!
                    canonical = self.unique_surnames[_surname_base(word)]
                elif word[0].isupper() and st in self.unique_firstnames:
                    canonical = self.unique_firstnames[st]
                elif word[0].isupper() and nk_w in self.exact_single_proper:
                    canonical = self.exact_single_proper[nk_w]
                elif len(word) >= 4 and st not in STOP_STEMS:
                    canonical = self.unique_phrases.get((st,))
                    if not canonical and nk_w in self.unique_abbr:
                        canonical = self.unique_abbr[nk_w]

            out.append(self._make_link(canonical, word) if canonical else word)
            tok_idx += 1
            pos_idx += 1

        return "".join(out)

    def link_text(self, text: str) -> str:
        text = self._link_ip_numbers(text)
        if not text or not self.vindex.allow_entity_wikilinks:
            return text
        context_stems = set(_ru_stem_sig(text))
        lines = text.splitlines(keepends=True)
        in_fence = False
        result_lines: list[str] = []
        for line in lines:
            if line.lstrip().startswith("```"):
                in_fence = not in_fence
                result_lines.append(line)
                continue
            if in_fence or re.match(r"^[ \t]*#{1,6}[ \t]+", line):
                result_lines.append(line)
                continue
            parts = PROTECTED_SPAN_RE.split(line)
            for idx in range(0, len(parts), 2):
                if parts[idx]:
                    parts[idx] = self._link_plain_segment(parts[idx], context_stems)
            result_lines.append("".join(parts))
        return "".join(result_lines)

    def format_prompt_rules(self) -> str:
        if not self.rules:
            return ""
        lines = ["### Правила различения тезок (строго сверяй контекст; при сомнении НЕ ставь ссылку):"]
        for r in self.rules:
            target = f"[[{r.canonical}]]" if r.canonical else f"{r.label} (заметка в базе не найдена - не линковать)"
            kws = ", ".join(sorted(r.kw_stems))
            lines.append(f"- {target}: контекст ({kws})")
        return "\n".join(lines)
