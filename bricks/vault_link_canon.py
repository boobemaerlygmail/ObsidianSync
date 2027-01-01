from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from lego_core import atomic_write_text, backup_file

P = chr(124)


def _alt(words: list[str]) -> str:
    return "(?:" + P.join(words) + ")"


WIKILINK_CAPTURE_RE = re.compile(r"\[\[([^\[\]#" + P + r"]+)(?:#[^\[\]" + P + r"]*)?(?:" + re.escape(P) + r"([^\[\]]+))?\]\]")
PROTECTED_SPAN_RE = re.compile(r"\[\[[^\]]+\]\]" + P + r"\[[^\]]+\]\([^\)]+\)" + P + r"https?://\S+" + P + r"`[^`]+`" + P + r"<!--[\s\S]*?-->")
DATE_STEM_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")
EXCLUDED_SCAN_DIRS = {".obsidian", ".trash", "backups", "handoff", "шаблоны", "промпты", "copilot", "_resours"}
PASSWORD_NAME_RE = re.compile(_alt(["парол", "password", "аккаунт", "secret", "token", "ключ", "логин", "pin"]), flags=re.IGNORECASE)

LINK_TARGET_DENYLIST = {
    "продукт", "продукты", "заказ", "суд", "дом", "работа", "деньги", "сумма", "рубль", "оплата",
    "покупка", "перевод", "возврат", "наличные", "карта", "касса", "чек", "план", "итог", "пол",
    "зал", "стол", "сны", "звук", "модели", "оборот", "подарки", "уборк", "инструкции", "доск",
    "ворот", "шея", "спина", "потолок", "табурет", "веранд", "подвал", "кухн", "грунт", "банк",
    "ремонт", "время", "место", "список", "реестр", "цели", "право", "бизнес", "связи", "система",
    "дневник", "прочее", "обучение", "readme", "index", "шаблон", "задачи",
}

SURFACE_STOPWORDS = {
    "заказ", "заказа", "заказе", "заказу", "сумма", "сумму", "деньги", "денег", "рубль", "рублей",
    "ноябрь", "декабрь", "январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август",
    "сентябрь", "октябрь", "месяц", "неделя", "день", "года", "работа", "работы", "время", "место",
    "часть", "стол", "мясо", "наличные", "наличными", "карта", "карту", "касса", "кассе", "половина",
    "вторая", "первая", "общая", "перевод", "оплата", "покупка", "возврат", "доход", "расход",
    "финансы", "итого", "баланс", "учет", "пробег", "запас", "хода", "ремонт", "ремонта",
    "комплектующие", "поздравление", "сотрудники", "сотрудников", "долг", "план", "цели", "право",
    "бизнес", "связи", "система", "дневник", "прочее", "траты", "повседневные", "продукты",
    "продуктов", "продуктах", "продуктами", "подарки", "здоровье", "красота", "развлечения", "жилье",
    "жильё", "найм", "аренда", "отпуск", "отпускные", "аванс", "утром", "вечером", "себе", "уборка",
    "уборки", "улица", "улице", "холодильник", "список", "реестр", "дорогу", "дороге", "взял",
    "купил", "передал", "отдал", "потрачено", "потратил", "заправил", "заправка", "литра", "литров",
    "кость", "кости", "костей", "настой", "настоящий", "маринад", "автора", "автор", "друга",
    "друзей", "друзьями", "соседа", "соседом", "знакомый", "клиент", "пол", "пола", "полу", "зал",
    "зала", "зале", "сны", "звук", "звука", "дом", "дома", "дому", "доме", "грунт", "грунтом",
    "девушки", "девушкой", "телефон", "телефона", "досуг", "бизнеса", "проекта", "проекту", "идеи",
}

AMBIGUOUS_SURNAME_STEMS = {"храмов", "кост", "леш", "маш", "влад", "сан", "белов", "песков", "рябов"}

TRUNCATED_NAME_PATTERNS: dict[str, tuple[str, list[str], bool]] = {
    "марин": ("марин", ["а", "ы", "е", "у", "ой", "ою", "ка", "ки", "ке", "ку", "кой"], True),
    "катерин": ("катерин", ["а", "ы", "е", "у", "ой", "ою"], True),
    "ирин": ("ирин", ["а", "ы", "е", "у", "ой", "ою"], True),
    "наст": ("наст", ["я", "и", "е", "ю", "ей", "енька", "еньки", "еньке", "еньку", "енькой"], True),
    "наташ": ("наташ", ["а", "и", "е", "у", "ей", "енька", "еньки", "еньке", "еньку"], True),
    "женьк": ("женьк", ["а", "и", "е", "у", "ой"], True),
    "димк": ("димк", ["а", "и", "е", "у", "ой"], True),
    "дим": ("дим", ["а", "ы", "е", "у", "ой"], True),
    "тимур": ("тимур", ["", "а", "у", "ом", "е"], True),
    "олег": ("олег", ["", "а", "у", "ом", "е"], True),
    "игнат": ("игнат", ["", "а", "у", "ом", "е"], True),
    "насыр": ("насыр", ["", "а", "у", "ом", "е"], True),
    "гидаят": ("гидаят", ["", "а", "у", "ом", "е"], True),
    "хасан": ("хасан", ["", "а", "у", "ом", "е"], True),
    "рафик": ("рафик", ["", "а", "у", "ом", "е"], True),
    "егор": ("егор", ["", "а", "у", "ом", "е"], True),
    "колян": ("колян", ["", "а", "у", "ом", "е"], True),
    "алиджан": ("алиджан", ["", "а", "у", "ом", "е"], True),
    "валентин": ("валентин", ["", "а", "у", "ом", "е"], True),
    "кост": ("кост", ["я", "ю", "е", "ей"], False),
    "леш": ("леш", ["а", "и", "е", "у", "ей"], False),
    "маш": ("маш", ["а", "и", "е", "у", "ей"], False),
    "влад": ("влад", ["", "а", "у", "ом", "е"], False),
    "сан": ("сан", ["я", "и", "е", "ю", "ей", "ёк", "ька", "ьку", "ьком"], False),
    "дюр": ("дюр", ["а", "ы", "е", "у", "ой"], False),
}

SPECIAL_TECH_AND_HUB_STEMS = {
    "n8n", "vpn", "obsidian", "gemini", "gologin", "mymeet", "antigravity",
    "пзго", "фссп", "скуд", "гибдд", "озон", "втб", "газпромбанк",
    "бенз", "машин", "савчука", "мой дом", "тарасково", "билимбай",
    "отопитель", "отопител", "архитектор", "зарплата на пзго", "пенсион",
    "финансовый учет", "ежемесячный контроль движения средств",
    "мои правовые и судебные дела", "автосервис", "требуется сделать в машине",
    "екатеринбург", "новоуральск", "первоуральск",
}

ALLOWED_FIN_STORAGE_STEMS = {
    "финансовый учет", "ежемесячный контроль движения средств", "зарплата на пзго",
    "пенсион", "бенз", "машин", "требуется сделать в машине", "долг", "фссп", "савчука",
}

RU_CASE_SUFFIX = _alt([
    "а", "я", "у", "ю", "ом", "ем", "ём", "ой", "ей", "ою", "ею",
    "е", "и", "ы", "ов", "ев", "ам", "ям", "ами", "ями", "ах", "ях",
    "ым", "им", "ых", "их", "ого", "его", "ому", "ему",
]) + "?"

AUTO_DUMP_YEAR_RE = re.compile(r"^202[4-7]\s*$")
AUTO_DUMP_ENTRY_RE = re.compile(r"^[ \t]+(?:\[\[)?\d{2}\.\d{2}\.\d{4}(?:\]\])?\s*[+\-]\s*\d")
AUTO_DUMP_SUMMARY_RE = re.compile(r"^[ \t]*📊\s*Итог\s+за\s+")



# V56B_PRECISION_GUARDS: строгая защита от 4 классов ложных ссылок (v2.1)
YEAR_ONLY_RE_V56B = re.compile(r"^" + _alt(["19", "20"]) + r"\d{2}$")
LINK_TARGET_DENYLIST.update({
    "изучить", "жизнь", "смысл", "продажи", "доход", "инвестиции", "контроль",
    "развод", "сайт", "жилье", "жильё", "операционные расходы", "лидогенерация",
    "почта", "e-mail", "email", "колес", "колеса", "долг",
})
SURFACE_STOPWORDS.update({
    "масло", "масла", "маслом", "маслу", "масле", "масл",
    "автомобиль", "автомобиля", "автомобилю", "автомобилем", "автомобиле", "автомобили",
    "квартира", "квартиры", "квартире", "квартиру", "квартирой", "квартир",
    "расход", "расходы", "расходов", "расходам", "расходах", "расходами",
    "доход", "доходы", "доходов", "доходам", "доходах",
    "инвестиции", "инвестиций", "инвестициям", "инвестициях",
    "долг", "долга", "долгу", "долгом", "долге", "долги", "долгов", "долгам",
    "изучить", "жизнь", "жизни", "жизнью", "смысл", "смысла", "смыслу", "смыслом",
    "продажи", "продаж", "продажам", "контроль", "контроля", "контролю", "контролем",
    "развод", "развода", "разводу", "разводе", "сайт", "сайта", "сайтом", "сайтов", "сайты",
    "жилье", "жильё", "жилья", "жилью", "почта", "почты", "почте", "почту", "почтой",
    "e-mail", "email", "колес", "колеса", "колёса", "колесах", "колесам",
    "фильтр", "фильтра", "фильтры", "фильтров", "ремни", "ремней", "ремень",
    "аккумулятор", "аккумулятора", "аккумуляторы",
    "операционные расходы", "лидогенерация", "лидогенерации",
})
COMMON_FIRST_NAMES_V56B = (
    "игор", "серг", "дмитр", "александр", "алексе", "андре", "михаил", "никола",
    "натал", "елен", "татьян", "светлан", "анн", "ольг", "иван", "максим",
    "владимир", "евген", "роман", "денис", "антон", "виктор", "павел", "артем",
    "артём", "кирилл", "иль", "юри", "константин", "валер", "вячеслав", "борис",
    "григор", "васил", "петр", "пётр", "георг", "станислав", "леонид", "геннад",
    "анатол", "вадим", "эдуард", "руслан", "марат", "мари", "ирин", "екатерин",
    "анастас", "дарь", "юли", "оксан", "людмил", "галин", "валентин",
    "саш", "миш", "серёж", "сереж", "паш", "толик", "волод", "витал",
)
NON_LINK_ALIASES_V56B = {
    "масл", "фильтр", "ремни", "тормозная система", "лобовое стекло", "аккумулятор",
    "автосервис", "обслуживание машины", "коммунальные платежи", "мои финансы",
}


def _is_ambig_first_to_surname_v56b(target: str, surface: str) -> bool:
    s_l, t_l = (surface or "").strip().lower(), (target or "").strip().lower()
    if not s_l or not t_l or " " in s_l:
        return False
    if t_l == s_l or s_l.startswith(t_l[:4]) or t_l.startswith(s_l[:4]):
        return False
    return any(s_l.startswith(b) for b in COMMON_FIRST_NAMES_V56B)

def is_legitimate_fin_storage_stem(stem: str) -> bool:
    low = (stem or "").strip().lower()
    return low in ALLOWED_FIN_STORAGE_STEMS or ("движение финансов" in low) or low.startswith("расходы в ")


def _stem_ru(word: str) -> str:
    w = (word or "").strip()
    if len(w) <= 4:
        return w
    low = w.lower()
    for suf in ("ий", "ый", "ой", "ия", "ья", "ь", "й", "а", "я", "о", "е"):
        if low.endswith(suf) and (len(w) - len(suf)) >= 4:
            return w[: -len(suf)]
    return w


def _is_person_note_file(path: Path, raw_head: str = "") -> bool:
    parts_low = [pt.lower() for pt in path.parts]
    if "связи" in parts_low:
        st_l = path.stem.strip().lower()
        if not any(w in st_l for w in ("хронология", "взаимодействие", "содержание", "договор", "скупка", "запрос", "чоо", "субсиди", "стрижка", "отношение")):
            return True
    return bool(raw_head and ("краткое досье" in raw_head.lower() or "роль и связи:" in raw_head.lower()))


def build_vault_link_canon(vault_root: Path, vindex: Any, save_path: Optional[Path] = None) -> dict[str, Any]:
    existing_stems: dict[str, str] = {}
    people_stems: set[str] = set()
    tech_hub_stems: set[str] = set()

    for _, p in getattr(vindex, "regular_notes", []):
        if not p.exists() or any(pt.lower() in EXCLUDED_SCAN_DIRS for pt in p.parts):
            continue
        st = p.stem.strip()
        if not st or st.startswith((".", "@", "_")) or DATE_STEM_RE.match(st) or YEAR_ONLY_RE_V56B.match(st) or PASSWORD_NAME_RE.search(st):
            continue
        low = st.lower()
        existing_stems[low] = st
        try:
            head = p.read_text(encoding="utf-8-sig", errors="ignore")[:1200]
        except Exception:
            head = ""
        if _is_person_note_file(p, head):
            people_stems.add(low)
        if low in SPECIAL_TECH_AND_HUB_STEMS:
            tech_hub_stems.add(low)

    surface_votes: dict[str, Counter] = defaultdict(Counter)
    target_total_refs: Counter = Counter()
    all_md: list[Path] = [p for _, p in getattr(vindex, "regular_notes", [])] + list(getattr(vindex, "dated_notes", {}).values())

    for md_p in all_md:
        if not md_p.exists() or any(pt.lower() in EXCLUDED_SCAN_DIRS for pt in md_p.parts):
            continue
        try:
            text = md_p.read_text(encoding="utf-8-sig", errors="ignore")
        except Exception:
            continue
        for m in WIKILINK_CAPTURE_RE.finditer(text):
            raw_t, raw_s = m.group(1).strip(), (m.group(2) or m.group(1)).strip()
            if not raw_t or not raw_s or DATE_STEM_RE.match(raw_t) or DATE_STEM_RE.match(raw_s):
                continue
            t_low, s_low = raw_t.lower(), raw_s.lower()
            if t_low in LINK_TARGET_DENYLIST or t_low not in existing_stems or len(s_low) < 3 or s_low in SURFACE_STOPWORDS:
                continue
            if any(bad in t_low for bad in ("движение финансов", "расходы в ", "неделя с ", "план на ", "харада", "handoff")):
                continue
            rt = existing_stems[t_low]
            surface_votes[s_low][rt] += 1
            target_total_refs[rt] += 1

    exact_map: dict[str, str] = {}
    for s_low, cnts in surface_votes.items():
        best_t, best_c = cnts.most_common(1)[0]
        if YEAR_ONLY_RE_V56B.match(s_low) or YEAR_ONLY_RE_V56B.match(best_t):
            continue
        if s_low in SURFACE_STOPWORDS or best_t.lower() in LINK_TARGET_DENYLIST:
            continue
        if _is_ambig_first_to_surname_v56b(best_t, s_low):
            continue
        _same_root = s_low.startswith(best_t.lower()[:4]) or best_t.lower().startswith(s_low[:4])
        if (best_c >= 1 if _same_root else best_c >= 3):
            exact_map[s_low] = best_t

    if "бенз" in existing_stems:
        for f in ("бенз", "бензин", "бензина", "бензину", "бензином", "бензине"): exact_map[f] = existing_stems["бенз"]
    if "машин" in existing_stems:
        for f in ("машина", "машины", "машине", "машину", "машиной"): exact_map.setdefault(f, existing_stems["машин"])
    if "зарплата на пзго" in existing_stems:
        for f in ("зарплата на пзго", "зарплаты на пзго", "зарплату на пзго", "зарплатой на пзго"): exact_map[f] = existing_stems["зарплата на пзго"]
    if "пенсион" in existing_stems:
        for f in ("пенсион", "пенсия", "пенсии", "пенсию", "пенсией"): exact_map.setdefault(f, existing_stems["пенсион"])
    for ok in ("отопитель", "отопител"):
        if ok in existing_stems:
            for f in ("отопитель", "отопителя", "отопителю", "отопителем", "отопителе"): exact_map[f] = existing_stems[ok]
            break
    for tk in tech_hub_stems:
        if tk not in LINK_TARGET_DENYLIST and tk not in SURFACE_STOPWORDS:
            exact_map[tk] = existing_stems[tk]

    cm_p = (save_path.parent if save_path is not None else Path(__file__).resolve().parent.parent / "handoff") / "canonical_storage_map.json"
    alias_to_canon: dict[str, str] = {}
    if cm_p.exists():
        try:
            alias_to_canon = (json.loads(cm_p.read_text(encoding="utf-8-sig")) or {}).get("alias_to_canonical") or {}
            for sk, tv in list(exact_map.items()):
                if tv.lower() in NON_LINK_ALIASES_V56B:
                    exact_map.pop(sk, None)
                elif tv.lower() in alias_to_canon and alias_to_canon[tv.lower()].lower() in existing_stems:
                    exact_map[sk] = existing_stems[alias_to_canon[tv.lower()].lower()]
            for ak, cv in alias_to_canon.items():
                if cv.lower() in existing_stems and ak not in NON_LINK_ALIASES_V56B and ak not in SURFACE_STOPWORDS and ak not in LINK_TARGET_DENYLIST:
                    exact_map.setdefault(ak, existing_stems[cv.lower()])
        except Exception:
            pass

    morph_targets: list[dict[str, Any]] = []
    for t_low, real_t in existing_stems.items():
        if t_low in LINK_TARGET_DENYLIST or t_low in alias_to_canon:
            continue
        if any(bad in t_low for bad in ("движение финансов", "расходы в ", "неделя с ", "план на ", "харада", "handoff")):
            continue
        is_p, is_t, refs = (t_low in people_stems), (t_low in tech_hub_stems), int(target_total_refs.get(real_t, 0))
        if not is_p and not is_t and refs < 2:
            continue
        morph_targets.append({"target": real_t, "is_person": is_p, "is_tech": is_t, "refs": refs})

    morph_targets.sort(key=lambda x: (-int(x["is_person"]), -int(x["refs"]), -len(x["target"])))
    canon = {
        "updated": datetime.now().strftime("%d.%m.%Y %H:%M"), "version": "2.0",
        "exact_count": len(exact_map), "morph_targets_count": len(morph_targets),
        "people_count": sum(1 for x in morph_targets if x["is_person"]),
        "denylist": sorted(LINK_TARGET_DENYLIST), "alias_to_canonical": alias_to_canon,
        "exact_map": dict(sorted(exact_map.items(), key=lambda kv: (-len(kv[0]), kv[0]))),
        "morph_targets": morph_targets,
    }
    if save_path is not None:
        atomic_write_text(save_path, json.dumps(canon, ensure_ascii=False, indent=2) + "\n")
    return canon


class VaultCanonicalLinker:
    def __init__(self, canon: dict[str, Any]) -> None:
        self.canon = canon or {}
        self.denylist = {x.lower() for x in (self.canon.get("denylist") or LINK_TARGET_DENYLIST)}
        self.alias_to_canon = {k.lower(): v for k, v in (self.canon.get("alias_to_canonical") or {}).items()}
        self.exact_map: dict[str, str] = dict(self.canon.get("exact_map") or {})
        self.people_targets_low = {str(x.get("target") or "").lower() for x in (self.canon.get("morph_targets") or []) if x.get("is_person")}
        self.rules: list[tuple[re.Pattern, str, bool, bool, bool]] = []
        self._compile_rules()

    def _compile_rules(self) -> None:
        seen_trunc: set[str] = set()
        mt_by_low = {str(x.get("target") or "").lower(): x for x in (self.canon.get("morph_targets") or [])}

        for st_low, (base, ends, allow_low_any) in TRUNCATED_NAME_PATTERNS.items():
            if st_low not in mt_by_low:
                continue
            target = str(mt_by_low[st_low]["target"])
            pat = re.compile(r"(?<![а-яёa-z0-9])(" + re.escape(base) + _alt(ends) + r")(?![а-яёa-z0-9])", flags=re.IGNORECASE)
            self.rules.append((pat, target, True, True, not allow_low_any))
            seen_trunc.add(st_low)

        for surf_low, target in sorted(self.exact_map.items(), key=lambda kv: (-len(kv[0]), kv[0])):
            t_low = target.lower()
            if len(surf_low) < 3 or surf_low in SURFACE_STOPWORDS or t_low in self.denylist:
                continue
            if t_low in seen_trunc and surf_low.startswith(t_low):
                continue
            is_p = t_low in self.people_targets_low
            is_amb = t_low in AMBIGUOUS_SURNAME_STEMS or surf_low in AMBIGUOUS_SURNAME_STEMS
            if len(surf_low) <= 4 and target.isupper():
                self.rules.append((re.compile(r"(?<![а-яёa-z0-9])(" + re.escape(target) + r")(?![а-яёa-z0-9])"), target, is_p, False, False))
            elif re.fullmatch(r"[a-z0-9][a-z0-9\-\.]{2,}", surf_low):
                self.rules.append((re.compile(r"(?<![а-яёa-z0-9])(" + re.escape(surf_low) + r")(?![а-яёa-z0-9])", flags=re.IGNORECASE), target, False, False, False))
            elif len(surf_low) <= 4 and target[0].isupper() and surf_low not in ("бенз", "пзго"):
                cap_s = surf_low[0].upper() + surf_low[1:]
                self.rules.append((re.compile(r"(?<![а-яёa-z0-9])(" + re.escape(cap_s) + r")(?![а-яёa-z0-9])"), target, is_p, is_p, False))
            else:
                self.rules.append((re.compile(r"(?<![а-яёa-z0-9])(" + re.escape(surf_low) + r")(?![а-яёa-z0-9])", flags=re.IGNORECASE), target, is_p, is_p, is_amb))

        for item in (self.canon.get("morph_targets") or []):
            target = str(item.get("target") or "").strip()
            t_low, is_p = target.lower(), bool(item.get("is_person"))
            if not target or t_low in self.denylist or t_low in SURFACE_STOPWORDS or t_low in seen_trunc or t_low in ("машин", "бенз", "пенсион"):
                continue
            words = target.split()
            if len(words) == 1 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-\.]{2,}", target):
                self.rules.append((re.compile(r"(?<![а-яёa-z0-9])(" + re.escape(target) + r")(?![а-яёa-z0-9])", flags=re.IGNORECASE), target, False, False, False))
            elif len(words) == 1 and re.fullmatch(r"[А-ЯЁа-яё\-]{4,}", target):
                base = _stem_ru(target)
                if len(base) >= 4:
                    is_amb = t_low in AMBIGUOUS_SURNAME_STEMS or base.lower() in AMBIGUOUS_SURNAME_STEMS
                    pat = re.compile(r"(?<![а-яёa-z0-9])(" + re.escape(base) + RU_CASE_SUFFIX + r")(?![а-яёa-z0-9])", flags=re.IGNORECASE)
                    self.rules.append((pat, target, is_p, is_p, is_amb or (not is_p and len(base) <= 5)))
            elif len(words) == 2 and all(len(w) >= 3 for w in words):
                b1, b2 = _stem_ru(words[0]), _stem_ru(words[1])
                if len(b1) >= 3 and len(b2) >= 3:
                    pat = re.compile(r"(?<![а-яёa-z0-9])(" + re.escape(b1) + RU_CASE_SUFFIX + r"\s+" + re.escape(b2) + RU_CASE_SUFFIX + r")(?![а-яёa-z0-9])", flags=re.IGNORECASE)
                    self.rules.append((pat, target, is_p, is_p, False))

        self.rules.sort(key=lambda r: (len(r[1].split()) > 1, len(r[1])), reverse=True)

    def _apply_outside_protected(self, text: str, fn) -> str:
        out: list[str] = []
        pos = 0
        for m in PROTECTED_SPAN_RE.finditer(text):
            if m.start() > pos: out.append(fn(text[pos : m.start()]))
            out.append(m.group(0))
            pos = m.end()
        if pos < len(text): out.append(fn(text[pos:]))
        return "".join(out)

    def strip_denied_wikilinks(self, text: str) -> str:
        return WIKILINK_CAPTURE_RE.sub(lambda m: (m.group(2) or m.group(1)).strip() if m.group(1).strip().lower() in self.denylist else m.group(0), text or "")

    def _self_excluded_targets(self, current_stem: str) -> set[str]:
        cur_l = (current_stem or "").strip().lower()
        if not cur_l: return set()
        ex = {cur_l}
        for w in cur_l.split():
            if len(w) >= 4: ex.add(w)
        for al, cn in self.alias_to_canon.items():
            if cn.lower() == cur_l: ex.add(al)
        return ex

    def link_line(self, line: str, current_stem: str = "", in_dossier: bool = False, flow_type: str = "", category: str = "") -> tuple[str, list[str]]:
        if not line or not line.strip():
            return line, []
        res = self.strip_denied_wikilinks(line)
        added: list[str] = []
        self_excl = self._self_excluded_targets(current_stem)

        sal_tgt = self.exact_map.get("зарплата на пзго")
        if flow_type == "income_active" and sal_tgt and sal_tgt.lower() not in self_excl and sal_tgt.lower() not in res.lower():
            new_r = self._apply_outside_protected(
                res,
                lambda seg: re.sub(r"(?<![а-яёa-z0-9])(зарплат[а-яё]{1,3})(?![а-яёa-z0-9])", lambda m: f"[[{sal_tgt}{P}{m.group(1)[0].upper() + m.group(1)[1:]} на ПЗГО]]", seg, count=1, flags=re.IGNORECASE),
            )
            if new_r != res:
                added.append(sal_tgt); res = new_r

        linked = {em.group(1).strip().lower() for em in WIKILINK_CAPTURE_RE.finditer(res)}
        for pat, target, is_p, cap_m, d_only_low in self.rules:
            t_low = target.lower()
            if t_low in self_excl or t_low in self.denylist or t_low in linked:
                continue
            hit: list[str] = []

            def _sub_seg(seg: str) -> str:
                if hit: return seg
                def _r(m: re.Match) -> str:
                    if hit: return m.group(0)
                    matched = m.group(1)
                    if matched.lower() in SURFACE_STOPWORDS: return matched
                    is_lw = matched[0].islower()
                    if is_lw and d_only_low and not in_dossier: return matched
                    if is_lw and is_p and not in_dossier and t_low not in TRUNCATED_NAME_PATTERNS: return matched
                    disp = " ".join((w[0].upper() + w[1:]) if w else w for w in matched.split(" ")) if (cap_m and matched[0].isalpha() and is_lw) else matched
                    hit.append(f"{target} ({disp})")
                    return f"[[{target}]]" if disp == target else f"[[{target}{P}{disp}]]"
                return pat.sub(_r, seg, count=1)

            res = self._apply_outside_protected(res, _sub_seg)
            if hit:
                linked.add(t_low); added.extend(hit)
        return res, added

    def link_description(self, desc: str, flow_type: str = "", category: str = "", current_stem: str = "") -> str:
        return self.link_line(desc, current_stem=current_stem, in_dossier=False, flow_type=flow_type, category=category)[0]

    def link_markdown_document(self, raw_text: str, current_stem: str = "") -> tuple[str, int, list[str]]:
        if not raw_text: return raw_text, 0, []
        nl = "\r\n" if "\r\n" in raw_text else "\n"
        out_lines: list[str] = []
        total_added = 0
        samples: list[str] = []
        in_fm = in_code = in_dos = False

        for idx, ln in enumerate(raw_text.splitlines()):
            st = ln.strip()
            if idx == 0 and st == "---": in_fm = True; out_lines.append(ln); continue
            if in_fm:
                out_lines.append(ln)
                if st == "---": in_fm = False
                continue
            if st.startswith("```"): in_code = not in_code; out_lines.append(ln); continue
            if in_code: out_lines.append(ln); continue
            if st.startswith("#"): in_dos = ("краткое досье" in st.lstrip("#").strip().lower()); out_lines.append(ln); continue
            if st.lower() == "краткое досье": in_dos = True; out_lines.append(ln); continue
            if re.match(r"^(?:\[\[)?20\d{2}(?:\]\])?\s*$", st) or st.startswith(("Консолидировано в единое хранилище:", "Единый бортовой журнал", "Хронологический учет ЖКХ")):
                in_dos = False; out_lines.append(ln); continue
            if idx <= 1 and not in_dos and ("тел." in st.lower() or "+7" in st or "г.р." in st.lower()):
                out_lines.append(ln); continue
            new_ln, added = self.link_line(ln, current_stem=current_stem, in_dossier=in_dos)
            if added:
                total_added += len(added)
                for a in added:
                    if len(samples) < 12: samples.append(a)
            out_lines.append(new_ln)
        return nl.join(out_lines) + (nl if raw_text.endswith(("\n", "\r\n")) else ""), total_added, samples


def detect_polluted_non_financial_notes(vindex: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for _, p in getattr(vindex, "regular_notes", []):
        if not p.exists() or is_legitimate_fin_storage_stem(p.stem) or any(pt.lower() in EXCLUDED_SCAN_DIRS for pt in p.parts): continue
        try: lines = p.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
        except Exception: continue
        fe = [i for i, ln in enumerate(lines) if AUTO_DUMP_ENTRY_RE.match(ln)]
        fs = [i for i, ln in enumerate(lines) if AUTO_DUMP_SUMMARY_RE.match(ln)]
        hy = any(AUTO_DUMP_YEAR_RE.match(ln.strip()) for ln in lines[:5])
        if (fe and (hy or fs)) or len(fs) >= 1:
            out.append({"path": p, "stem": p.stem, "fin_entries": len(fe), "fin_summaries": len(fs), "has_year_header": hy, "total_lines": len(lines)})
    return out


def clean_polluted_non_financial_note(note_path: Path) -> tuple[bool, int]:
    if not note_path.exists() or is_legitimate_fin_storage_stem(note_path.stem): return False, 0
    raw = note_path.read_text(encoding="utf-8-sig", errors="ignore")
    nl = "\r\n" if "\r\n" in raw else "\n"
    kept: list[str] = []
    rem = 0; in_t = False
    for ln in raw.splitlines():
        st = ln.strip()
        if not in_t and AUTO_DUMP_YEAR_RE.match(st) and (len(ln) == len(ln.lstrip(" \t"))): in_t = True; rem += 1; continue
        if in_t:
            if not st or ln[:1] in (" ", "\t") or AUTO_DUMP_SUMMARY_RE.match(ln): rem += 1; continue
            in_t = False
        if AUTO_DUMP_SUMMARY_RE.match(ln): rem += 1; continue
        kept.append(ln)
    while kept and not kept[0].strip(): kept.pop(0)
    nt = nl.join(kept).rstrip() + nl if kept else ""
    if rem == 0 or nt == raw: return False, 0
    backup_file(note_path, tag="clean_polluted_storage"); atomic_write_text(note_path, nt)
    return True, rem