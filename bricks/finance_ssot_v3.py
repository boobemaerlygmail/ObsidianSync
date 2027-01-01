from __future__ import annotations

import functools
import hashlib
import json
import operator
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Literal, Optional

from bricks.active_director_v4 import clean_for_telegram
from lego_core import atomic_write_text, backup_file, ensure_clickable_dates_in_md

FlowType = Literal["income_active", "income_passive", "expense", "transfer", "refund"]
Direction = Literal["in", "out"]
TxStatus = Literal["estimated", "confirmed", "reconciled", "superseded", "void"]
EvidenceLevel = Literal["estimate_voice", "diary_text", "manual_entry", "bank_export", "fiscal_receipt"]

EVIDENCE_WEIGHT: dict[str, int] = {
    "estimate_voice": 10, "diary_text": 20, "manual_entry": 40, "bank_export": 80, "fiscal_receipt": 100,
}

P = chr(124)


def _alt(words: list[str]) -> str:
    return "(?:" + P.join(words) + ")"


MONTH_NAMES_NOM = {
    1: "Январь", 2: "Февраль", 3: "Март", 4: "Апрель", 5: "Май", 6: "Июнь",
    7: "Июль", 8: "Август", 9: "Сентябрь", 10: "Октябрь", 11: "Ноябрь", 12: "Декабрь",
}
MONTH_NAMES_PREP = {
    1: "январе", 2: "феврале", 3: "марте", 4: "апреле", 5: "мае", 6: "июне",
    7: "июле", 8: "августе", 9: "сентябре", 10: "октябре", 11: "ноябре", 12: "декабре",
}
MONTH_PREP_TO_NUM = {v: k for k, v in MONTH_NAMES_PREP.items()}

RUB_ALT = _alt([r"руб\.?", r"р\.?", "₽", "USD", "EUR", r"\$", "€"])
NUM_PAT = _alt([r"\d{1,3}(?:[ \u00a0]\d{3})+", r"\d+"]) + r"(?:[.,]\d{1,2})?"

DATE_HDR_RE = re.compile(r"^(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?\s*$")
TAG_RE = re.compile(r"\s*<!--\s*fin:(\{.*?\})\s*-->\s*$")

# Поддержка ОБОИХ форматов: с двоеточием («- -1 000 руб. - Дом и ЖКХ: ...») И без двоеточия («- +65 838,43 руб. - Пенсия»)
OP_LINE_COLON_RE = re.compile(
    r"^[-*–•]\s*(~)?([+\-])\s*(" + NUM_PAT + r")\s*" + RUB_ALT + r"\s*[-–:]\s*([^:]+?)\s*:\s*(.*)$",
    flags=re.IGNORECASE,
)
OP_LINE_PLAIN_RE = re.compile(
    r"^[-*–•]\s*(~)?([+\-])\s*(" + NUM_PAT + r")\s*" + RUB_ALT + r"\s*[-–:]?\s*(.+)$",
    flags=re.IGNORECASE,
)
INLINE_OLD_OP_RE = re.compile(
    r"^(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?\s*(~)?([+\-])\s*(" + NUM_PAT + r")\s*" + RUB_ALT + r"\s*[-–:]?\s*(.*)$",
    flags=re.IGNORECASE,
)

# Исправлено v3.3: строгое окончание после «руб.»/«р.»/«₽» (НЕ отрезает заглавную «Р» в «Развлечения»!)
BROKEN_PREFIX_RE = re.compile(
    r"^(?:(?:" + _alt([r"руб\.?", r"р\.", "₽"]) + r")(?![а-яёa-z])\s*[-–:.]*\s*)+",
    flags=re.IGNORECASE,
)

WIKILINK_SPAN_RE = re.compile(r"\[\[[^\]]+\]\]" + P + r"https?://\S+" + P + r"`[^`]+`")

# Стоп-лист общих слов, которые НЕ должны автоматически превращаться в вики-ссылки
ENTITY_LINK_STOPWORDS = {
    "заказ", "сумма", "сумму", "деньги", "рубль", "рублей", "ноябрь", "декабрь", "январь",
    "февраль", "март", "апрель", "июнь", "июль", "август", "сентябрь", "октябрь",
    "месяц", "неделя", "день", "года", "работа", "работы", "время", "место", "часть",
    "стол", "мясо", "наличные", "наличными", "карта", "карту", "касса", "кассе",
    "половина", "вторая", "первая", "общая", "перевод", "оплата", "покупка", "возврат",
    "доход", "расход", "финансы", "итого", "баланс", "учет", "пробег", "запас", "хода",
    "ремонт", "ремонта", "комплектующие", "поздравление", "сотрудники", "сотрудников",
    "долг", "план", "цели", "право", "бизнес", "связи", "система", "дневник", "прочее",
    "траты", "повседневные", "продукты", "подарки", "здоровье", "красота", "развлечения",
    "жилье", "жильё", "найм", "аренда", "отпуск", "отпускные", "аванс", "утром", "вечером",
    "себе", "уборка", "уборки", "улица", "улице", "холодильник", "список", "реестр",
}

ENTITY_RU_CASE_SUFFIX = _alt(["а","я","у","ю","ом","ем","ём","ой","ей","ою","ею","е","и","ы","ов","ев","ам","ям","ами","ями","ах","ях","ым","им","ых","их","ого","его","ому","ему"]) + "?"
ENTITY_EXPLICIT_SHORT_UPPER = {"ПЗГО", "КПП", "ВТБ", "ФССП", "ОЗОН", "ГСЭ", "АЗС"}


def to_minor(amount: Any) -> int:
    s = str(amount).replace(" ", "").replace("\u00a0", "").replace(",", ".").strip()
    return int((Decimal(s) * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def fmt_minor(minor: int, currency: str = "руб.") -> str:
    sign = "-" if minor < 0 else ""
    whole, frac = divmod(abs(int(minor)), 100)
    w_s = f"{whole:,}".replace(",", " ")
    return f"{sign}{w_s} {currency}" if frac == 0 else f"{sign}{w_s},{frac:02d} {currency}"


def _stem_match(pattern_word: str, haystack: str) -> bool:
    w = re.escape((pattern_word or "").strip().lower())
    return bool(w) and bool(re.search(r"(?<![а-яёa-z0-9])" + w, haystack))


def _first_day_next_month(y: int, m: int) -> date:
    return date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)


def _strip_wikilinks(text: str) -> str:
    s = re.sub(r"\[\[[^\]" + P + r"]+" + re.escape(P) + r"([^\]]+)\]\]", r"\1", text or "")
    return re.sub(r"\[\[([^\]]+)\]\]", r"\1", s)


def _clean_visible_cat(raw_cat: str) -> str:
    s = clean_for_telegram(_strip_wikilinks(raw_cat or ""), max_len=60).strip(" :-–•\t")
    s = BROKEN_PREFIX_RE.sub("", s).strip(" :-–•\t")
    if not s:
        return ""
    if s.lower() == "азвлечения и саморазвитие":
        return "Развлечения и саморазвитие"
    return (s[0].upper() + s[1:]) if (s[0].isalpha() and s[0].islower()) else s


def _clean_visible_desc(raw_desc: str) -> str:
    """Очищает описание для Markdown, СТРОГО СОХРАНЯЯ все [[вики-ссылки]] Obsidian!"""
    s = (raw_desc or "").replace("\r", " ").replace("\n", " ").strip(" :-–•\t")
    s = re.sub(r"\s{2,}", " ", s)
    s = BROKEN_PREFIX_RE.sub("", s).strip(" :-–•\t")
    s = re.sub(r"^[+\-]?\s*" + NUM_PAT + r"\s*" + RUB_ALT + r"\s*[-–:]?\s*", "", s, flags=re.IGNORECASE).strip()
    return s[:280]


def _norm_fp_text(s: str) -> str:
    return re.sub(r"\s+", " ", _strip_wikilinks(s or "").lower()).strip()[:90]


class VaultEntityAutoLinker:
    """Автоматически выделяет кликабельными [[вики-ссылками]] реальные заметки Obsidian Vault
    (людей из Связи\\, профильные заметки ПЗГО, Зарплата на ПЗГО, пенсион, отопитель и др.)
    без создания несуществующих ссылок и без вложения [[...]] внутри [[...]]."""

    def __init__(self, vindex: Any) -> None:
        self.stem_set_low: dict[str, str] = {}
        self.rules: list[tuple[re.Pattern, str]] = []
        if vindex is not None:
            self._build_from_vindex(vindex)

    def _stem_word_ru(self, word: str) -> str:
        w = word.strip()
        if len(w) <= 4:
            return w
        low = w.lower()
        for suf in ("ий", "ый", "ой", "ия", "ья", "ь", "й", "а", "я", "о", "е"):
            if low.endswith(suf) and (len(w) - len(suf)) >= 4:
                return w[: -len(suf)]
        return w

    def _build_from_vindex(self, vindex: Any) -> None:
        raw_notes: list[tuple[int, str]] = []
        for _, p in getattr(vindex, "regular_notes", []):
            stem = p.stem.strip()
            if not stem or stem.startswith((".", "@", "_")):
                continue
            low = stem.lower()
            if low in ENTITY_LINK_STOPWORDS or re.match(r"^\d{2}\.\d{2}\.\d{4}$", stem):
                continue
            if any(skip in low for skip in ("движение финансов", "расходы в ", "неделя с ", "план на ", "харада", "handoff")):
                continue
            self.stem_set_low[low] = stem

            parts_low = [pt.lower() for pt in p.parts]
            prio = 10
            if "связи" in parts_low:
                prio = 90
            elif low in ("зарплата на пзго", "пзго", "пенсион", "мой дом", "тарас", "тарасково", "машин", "бенз", "отопитель", "архитектор", "ozon", "билимбай", "пятерочка", "башкирские продукты"):
                prio = 95
            elif len(stem) >= 6 and len(stem.split()) <= 2:
                prio = 40
            else:
                continue
            raw_notes.append((prio, stem))

        # Сортируем: более длинные и приоритетные фразы первыми
        raw_notes.sort(key=lambda x: (-x[0], -len(x[1])))
        seen_stems: set[str] = set()

        # Спецправило для «Зарплаты на ПЗГО» (если заметка существует в Vault)
        if "зарплата на пзго" in self.stem_set_low:
            real_sal = self.stem_set_low["зарплата на пзго"]
            self.rules.append((
                re.compile(r"(?<![а-яёa-z0-9])(зарплат[а-яё]{1,3}\s+(?:на" + P + r"с)\s+пзго)(?![а-яёa-z0-9])", flags=re.IGNORECASE),
                real_sal,
            ))

        for prio, stem in raw_notes:
            low = stem.lower()
            if low in seen_stems:
                continue
            seen_stems.add(low)

            words = stem.split()
            # 1) Короткие заглавные аббревиатуры (ПЗГО, ВТБ, ФССП и т.п.)
            if len(words) == 1 and stem.upper() in ENTITY_EXPLICIT_SHORT_UPPER:
                pat = re.compile(r"(?<![а-яёa-z0-9])(" + re.escape(stem) + r")(?![а-яёa-z0-9])")
                self.rules.append((pat, stem))
                continue

            # 2) Одиночное слово (фамилия, имя, название места/предмета длиной >= 4)
            if len(words) == 1 and len(stem) >= 4 and re.fullmatch(r"[А-ЯЁа-яёA-Za-z\-]+", stem):
                if low in ("машин", "бенз", "пенсион"):
                    continue
                if prio >= 90 and len(stem) == 4 and stem[0].isupper() and stem[-1].lower() in ("а", "я"):
                    # Короткие имена из Связи\ вроде «Маша» -> «Маш» + падежи с обязательной заглавной!
                    pat = re.compile(r"(?<![а-яёa-z0-9])(" + re.escape(stem[:-1]) + _alt(["а", "я", "и", "ы", "е", "у", "ю", "ей", "ой"]) + r")(?![а-яёa-z0-9])")
                    self.rules.append((pat, stem))
                    continue
                base_st = self._stem_word_ru(stem)
                if len(base_st) < 4:
                    continue
                if prio >= 90 and stem[0].isupper() and len(base_st) <= 5:
                    pat = re.compile(r"(?<![а-яёa-z0-9])(" + re.escape(base_st) + ENTITY_RU_CASE_SUFFIX + r")(?![а-яёa-z0-9])")
                else:
                    pat = re.compile(r"(?<![а-яёa-z0-9])(" + re.escape(base_st) + ENTITY_RU_CASE_SUFFIX + r")(?![а-яёa-z0-9])", flags=re.IGNORECASE)
                self.rules.append((pat, stem))
                continue

            # 3) Двухсловные названия («Мой дом», «Башкирские продукты», «Сергей Мартынюк»)
            if len(words) == 2 and all(len(w) >= 3 for w in words):
                b1 = self._stem_word_ru(words[0])
                b2 = self._stem_word_ru(words[1])
                if len(b1) >= 3 and len(b2) >= 3:
                    pat = re.compile(
                        r"(?<![а-яёa-z0-9])(" + re.escape(b1) + ENTITY_RU_CASE_SUFFIX + r"\s+" + re.escape(b2) + ENTITY_RU_CASE_SUFFIX + r")(?![а-яёa-z0-9])",
                        flags=re.IGNORECASE,
                    )
                    self.rules.append((pat, stem))

    def _apply_outside_links(self, text: str, fn) -> str:
        out: list[str] = []
        pos = 0
        for m in WIKILINK_SPAN_RE.finditer(text):
            if m.start() > pos:
                out.append(fn(text[pos : m.start()]))
            out.append(m.group(0))
            pos = m.end()
        if pos < len(text):
            out.append(fn(text[pos:]))
        return "".join(out)

    def link_description(self, desc: str, flow_type: str = "", category: str = "") -> str:
        if not desc or not self.rules:
            return desc
        res = desc

        # Специальный случай для активного дохода ПЗГО: если написано «вторая половина зарплаты за ноябрь», выделяем «Зарплаты на ПЗГО»
        if flow_type == "income_active" and "зарплата на пзго" in self.stem_set_low and "зарплата на пзго" not in res.lower():
            real_sal = self.stem_set_low["зарплата на пзго"]

            def _repl_sal(seg: str) -> str:
                return re.sub(
                    r"(?<![а-яёa-z0-9])(зарплат[а-яё]{1,3})(?![а-яёa-z0-9])",
                    lambda m: f"[[{real_sal}{P}{m.group(1)[0].upper() + m.group(1)[1:]} на ПЗГО]]",
                    seg,
                    count=1,
                    flags=re.IGNORECASE,
                )

            res = self._apply_outside_links(res, _repl_sal)

        # Специальный случай для пенсии: «пенсия» -> пенсион
        if flow_type == "income_passive" and "пенсион" in self.stem_set_low and "пенсион" not in res.lower():
            real_pen = self.stem_set_low["пенсион"]
            res = self._apply_outside_links(
                res,
                lambda seg: re.sub(
                    r"(?<![а-яёa-z0-9])(пенси[яиюей])(?![а-яёa-z0-9])",
                    lambda m: f"[[{real_pen}{P}{m.group(1)}]]",
                    seg,
                    count=1,
                    flags=re.IGNORECASE,
                ),
            )

        linked_targets: set[str] = set()
        for pat, target_stem in self.rules:
            if target_stem.lower() in linked_targets:
                continue
            if f"[[{target_stem.lower()}" in res.lower():
                linked_targets.add(target_stem.lower())
                continue

            did_match = False

            def _sub_seg(seg: str) -> str:
                nonlocal did_match
                if did_match:
                    return seg

                def _r(m: re.Match) -> str:
                    nonlocal did_match
                    matched = m.group(1)
                    if matched.lower() in ENTITY_LINK_STOPWORDS:
                        return matched
                    did_match = True
                    if matched.lower() == target_stem.lower():
                        return f"[[{target_stem}]]"
                    return f"[[{target_stem}{P}{matched}]]"

                return pat.sub(_r, seg, count=1)

            res = self._apply_outside_links(res, _sub_seg)
            if did_match:
                linked_targets.add(target_stem.lower())

        return res


class SimpleFileLock:
    def __init__(self, lock_path: Path, timeout_sec: float = 15.0, stale_sec: float = 90.0) -> None:
        self.lock_path = lock_path
        self.timeout_sec = timeout_sec
        self.stale_sec = stale_sec
        self._fd: Optional[int] = None

    def __enter__(self) -> SimpleFileLock:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + self.timeout_sec
        while True:
            try:
                flags = functools.reduce(operator.or_, (os.O_CREAT, os.O_EXCL, os.O_WRONLY))
                self._fd = os.open(str(self.lock_path), flags)
                os.write(self._fd, f"{os.getpid()}:{time.time()}\n".encode("utf-8"))
                return self
            except FileExistsError:
                try:
                    if (time.time() - self.lock_path.stat().st_mtime) > self.stale_sec:
                        self.lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.time() >= deadline:
                    return self
                time.sleep(0.15)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
            try:
                self.lock_path.unlink(missing_ok=True)
            except OSError:
                pass


@dataclass
class ClassificationRule:
    rule_id: str
    direction: Direction
    flow_type: FlowType
    category: str
    sub_category: str = ""
    expense_tier: str = "base"
    keywords: list[str] = field(default_factory=list)
    exclude_keywords: list[str] = field(default_factory=list)
    merchants: list[str] = field(default_factory=list)
    min_amount_minor: Optional[int] = None
    max_amount_minor: Optional[int] = None
    priority: int = 50


@dataclass
class OperatorFinanceProfile:
    operator_id: str
    base_currency: str = "руб."
    reconcile_window_days: int = 3
    auto_reconcile_tolerance_pct: float = 0.15
    hitl_tolerance_pct: float = 0.35
    min_hitl_score: float = 0.50
    accounts: list[str] = field(default_factory=lambda: ["Основной", "Наличные"])
    salary_note_name: str = ""
    pension_note_name: str = ""
    passive_sub_labels: dict[str, str] = field(default_factory=lambda: {
        "pension": "Пенсия", "combat": "Ежемесячные выплаты (ЕДВ)",
        "housing": "Компенсация за найм жилья", "invest": "Инвестиции и ценные бумаги", "rent": "Доход от аренды",
    })
    category_aliases: dict[str, str] = field(default_factory=dict)
    wiki_link_categories: dict[str, str] = field(default_factory=dict)
    rules: list[ClassificationRule] = field(default_factory=list)

    @classmethod
    def from_json_file(cls, path: Path) -> OperatorFinanceProfile:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        raw_rules = data.pop("rules", []) or []
        return cls(rules=[ClassificationRule(**r) for r in raw_rules if isinstance(r, dict)], **data)

    def to_json_file(self, path: Path) -> None:
        atomic_write_text(path, json.dumps(asdict(self), ensure_ascii=False, indent=2) + "\n")


@dataclass
class FinancialTx:
    tx_id: str
    cash_date: str
    accrual_ym: str
    direction: Direction
    flow_type: FlowType
    category: str
    sub_category: str = ""
    expense_tier: str = "base"
    amount_minor: int = 0
    orig_amount_minor: int = 0
    orig_currency: str = "руб."
    status: TxStatus = "confirmed"
    evidence_level: EvidenceLevel = "diary_text"
    source_id: str = ""
    fiscal_key: Optional[str] = None
    split_group: Optional[str] = None
    merchant: str = ""
    description: str = ""
    account: str = "default"
    linked_category: str = ""
    supersedes_id: Optional[str] = None
    superseded_by: Optional[str] = None

    def fingerprint_base(self) -> str:
        return f"{self.cash_date};{self.direction};{int(self.amount_minor)};{self.category.lower()};{_norm_fp_text(self.description)}"

    def soft_key(self) -> str:
        return f"{self.cash_date};{_norm_fp_text(self.description)}"

    def to_meta_dict(self, base_currency: str = "руб.") -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.tx_id, "d": self.cash_date, "acc": self.accrual_ym,
            "dir": self.direction, "fl": self.flow_type, "cat": self.category,
            "amt": int(self.amount_minor), "st": self.status, "ev": self.evidence_level,
        }
        if self.sub_category: d["sub"] = self.sub_category
        if self.flow_type == "expense" and self.expense_tier != "base": d["tier"] = self.expense_tier
        if self.orig_currency != base_currency or self.orig_amount_minor != self.amount_minor:
            d["oamt"], d["ocur"] = int(self.orig_amount_minor), self.orig_currency
        if self.source_id: d["src"] = self.source_id
        if self.fiscal_key: d["fk"] = self.fiscal_key
        if self.split_group: d["grp"] = self.split_group
        if self.merchant: d["m"] = self.merchant
        if self.account and self.account != "default": d["ac"] = self.account
        if self.linked_category: d["lcat"] = self.linked_category
        if self.supersedes_id: d["sup"] = self.supersedes_id
        if self.superseded_by: d["by"] = self.superseded_by
        return d

    def to_markdown_line(
        self,
        base_currency: str = "руб.",
        wiki_link_categories: Optional[dict[str, str]] = None,
        entity_linker: Optional[VaultEntityAutoLinker] = None,
    ) -> str:
        """100% чистая строка Markdown с кликабельными [[вики-ссылками]] и БЕЗ <!-- fin:... -->!"""
        tilde = "~" if self.status == "estimated" else ""
        sgn = "+" if self.direction == "in" else "-"
        cat_disp = (wiki_link_categories or {}).get(self.category, self.category)
        desc_s = (self.description or self.merchant or self.category).strip()
        if entity_linker is not None:
            desc_s = entity_linker.link_description(desc_s, flow_type=self.flow_type, category=self.category)
        fx_note = ""
        if self.orig_currency != base_currency:
            cand_fx = f" ({fmt_minor(self.orig_amount_minor, self.orig_currency)})"
            if not desc_s.endswith(cand_fx):
                fx_note = cand_fx
        return f"- {tilde}{sgn}{fmt_minor(self.amount_minor, base_currency)} - {cat_disp}: {desc_s}{fx_note}"

    def to_legacy_ledger_dict(self) -> dict[str, Any]:
        dt_obj = date.fromisoformat(self.cash_date)
        if self.flow_type == "income_active":
            l_tt, t_skip = "income_active", False
        elif self.flow_type == "income_passive":
            l_tt, t_skip = "income_passive", False
        elif self.flow_type == "expense":
            l_tt, t_skip = ("expense_wants" if self.expense_tier == "wants" else "expense_base"), False
        else:
            l_tt, t_skip = "transfer", True
        return {
            "tx_id": self.tx_id, "date_iso": self.cash_date, "date_str": dt_obj.strftime("%d.%m.%Y"),
            "accrual_ym": self.accrual_ym, "year": dt_obj.year, "month": dt_obj.month,
            "direction": self.direction, "tx_type": l_tt, "flow_type": self.flow_type,
            "category": self.category, "passive_sub": self.sub_category if self.flow_type == "income_passive" else "",
            "transfer_skip": t_skip, "amount_rub": round(self.amount_minor / 100.0, 2),
            "amount_minor": int(self.amount_minor), "status": self.status,
            "evidence_level": self.evidence_level, "description": clean_for_telegram(self.description, max_len=240),
            "source": self.source_id,
        }


@dataclass
class PendingHITLItem:
    hitl_id: str
    incoming_tx: dict[str, Any]
    candidate_tx_id: str
    candidate_summary: str
    reason: str
    score: float
    created_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))


@dataclass
class IngestResult:
    action: Literal["inserted", "duplicate_skipped", "auto_reconciled", "queued_hitl"]
    tx: Optional[FinancialTx] = None
    replaced_tx: Optional[FinancialTx] = None
    hitl_item: Optional[PendingHITLItem] = None
    reason: str = ""


class MarkdownFinanceSSOT:
    """Чистый Markdown-первичный массив (с кликабельными [[вики-ссылками]]) + Sidecar finance_meta_index.json."""

    def __init__(
        self,
        vault_root: Path,
        daily_dir: Path,
        handoff_dir: Path,
        profile: OperatorFinanceProfile,
        entity_linker: Optional[VaultEntityAutoLinker] = None,
    ) -> None:
        self.vault_root = Path(vault_root)
        self.daily_dir = Path(daily_dir)
        self.handoff_dir = Path(handoff_dir)
        self.profile = profile
        self.entity_linker = entity_linker
        self.meta_index_path = self.handoff_dir / "finance_meta_index.json"
        self.hitl_path = self.handoff_dir / "finance_hitl_queue.json"
        self.lock_path = self.handoff_dir / "finance_ssot.lock"

    def lock(self) -> SimpleFileLock:
        return SimpleFileLock(self.lock_path)

    def normalize_category_name(self, raw_cat: str) -> str:
        c = _clean_visible_cat(raw_cat)
        if not c:
            return ""
        return self.profile.category_aliases.get(c.lower(), c)

    def month_note_path(self, year: int, month: int) -> Path:
        prep = MONTH_NAMES_PREP[month]
        for stem in (f"Движение финансов в {prep} {year}", f"Движение финансов в {prep} {year} года"):
            for base_d in (self.daily_dir, self.vault_root):
                cand = base_d / f"{stem}.md"
                if cand.exists():
                    return cand
        return self.daily_dir / f"Движение финансов в {prep} {year}.md"

    def _load_meta_index(self) -> dict[str, Any]:
        if not self.meta_index_path.exists():
            return {"version": "3.3", "months": {}}
        try:
            d = json.loads(self.meta_index_path.read_text(encoding="utf-8-sig"))
            if isinstance(d, dict) and isinstance(d.get("months"), dict):
                return d
        except Exception:
            pass
        return {"version": "3.3", "months": {}}

    def _save_meta_month(self, year: int, month: int, txs: list[FinancialTx]) -> None:
        idx = self._load_meta_index()
        ym_key = f"{year:04d}-{month:02d}"
        exact_map: dict[str, dict[str, Any]] = {}
        soft_map: dict[str, dict[str, Any]] = {}
        occ_cnt: dict[str, int] = {}
        for t in txs:
            fp = t.fingerprint_base()
            occ = occ_cnt.get(fp, 0)
            occ_cnt[fp] = occ + 1
            md_d = t.to_meta_dict(self.profile.base_currency)
            exact_map[f"{fp}#{occ}"] = md_d
            if t.status not in ("superseded", "void"):
                soft_map.setdefault(t.soft_key(), md_d)
        new_entry = {"exact": exact_map, "soft": soft_map}
        if idx["months"].get(ym_key) == new_entry:
            return
        idx["version"] = "3.3"
        idx["updated"] = datetime.now().strftime("%d.%m.%Y %H:%M")
        idx["months"][ym_key] = new_entry
        atomic_write_text(self.meta_index_path, json.dumps(idx, ensure_ascii=False, indent=2) + "\n")

    def ensure_monthly_control_link(self, mov_path: Path) -> bool:
        ctrl = self.daily_dir / "Ежемесячный контроль движения средств.md"
        link = f"[[{mov_path.stem}]]"
        if not ctrl.exists():
            atomic_write_text(ctrl, f"[[Финансовый учет]]:\n\n{link}\n")
            return True
        raw = ctrl.read_text(encoding="utf-8-sig", errors="ignore")
        if link.lower() in raw.lower():
            return False
        nl = "\r\n" if "\r\n" in raw else "\n"
        lines = raw.splitlines()
        ins = next((i + 1 for i, ln in enumerate(lines[:10]) if "Финансовый учет" in ln), 0)
        while ins < len(lines) and not lines[ins].strip():
            ins += 1
        lines.insert(ins, link)
        backup_file(ctrl, tag="ssot_v33_ctrl")
        atomic_write_text(ctrl, nl.join(lines).rstrip() + nl)
        return True

    def classify(
        self,
        direction: Direction,
        amount_minor: int,
        description: str,
        merchant: str = "",
        raw_cat: str = "",
        explicit_flow: Optional[FlowType] = None,
        explicit_category: Optional[str] = None,
    ) -> tuple[FlowType, str, str, str]:
        norm_cat = self.normalize_category_name(explicit_category or raw_cat)
        if explicit_flow and norm_cat:
            tier = "wants" if explicit_flow == "expense" and norm_cat in (
                "Подарки и благотворительность", "Развлечения и саморазвитие", "Красота и уход"
            ) else "base"
            return explicit_flow, norm_cat, "", tier

        haystack = f"{merchant} {norm_cat} {_strip_wikilinks(description)}".lower()
        for rule in sorted(self.profile.rules, key=lambda r: r.priority, reverse=True):
            if rule.direction != direction:
                continue
            if rule.min_amount_minor is not None and amount_minor < rule.min_amount_minor:
                continue
            if rule.max_amount_minor is not None and amount_minor > rule.max_amount_minor:
                continue
            if any(_stem_match(ex, haystack) for ex in rule.exclude_keywords):
                continue
            if any(_stem_match(m, haystack) for m in rule.merchants):
                return rule.flow_type, rule.category, rule.sub_category, rule.expense_tier
            if any(_stem_match(k, haystack) for k in rule.keywords):
                return rule.flow_type, rule.category, rule.sub_category, rule.expense_tier

        if direction == "in":
            return "transfer", norm_cat or "Прочее движение средств", "", "base"
        return "expense", norm_cat or "Повседневные траты", "", "base"

    def parse_markdown_text(self, raw: str, year: int, month: int, stem_label: str = "") -> tuple[list[FinancialTx], bool]:
        idx_m = self._load_meta_index().get("months", {}).get(f"{year:04d}-{month:02d}", {})
        exact_meta: dict[str, dict[str, Any]] = idx_m.get("exact") or {}
        soft_meta: dict[str, dict[str, Any]] = idx_m.get("soft") or {}

        txs: list[FinancialTx] = []
        needs_rewrite = False
        cur_date: Optional[date] = None
        in_archive = False
        occ_seen: dict[str, int] = {}

        for line_i, ln in enumerate((raw or "").splitlines()):
            st = ln.strip()
            if not st:
                continue
            if st.startswith("## "):
                in_archive = ("архив сверенных оценок" in st.lower())
                continue
            if st.startswith(("📊", "📅", "🏆", "#")):
                continue
            m_d = DATE_HDR_RE.match(st)
            if m_d:
                try:
                    cur_date = datetime.strptime(m_d.group(1), "%d.%m.%Y").date()
                except ValueError:
                    cur_date = None
                continue

            m_tag = TAG_RE.search(st)
            inline_tag: Optional[dict[str, Any]] = None
            visible = st
            if m_tag:
                needs_rewrite = True
                try:
                    inline_tag = json.loads(m_tag.group(1))
                except Exception:
                    inline_tag = None
                visible = st[: m_tag.start()].strip()

            tilde_vis = False
            dir_vis: Optional[Direction] = None
            amt_vis = 0
            cat_vis = ""
            desc_vis = ""

            m_col = OP_LINE_COLON_RE.match(visible)
            if m_col:
                tilde_vis = bool(m_col.group(1))
                dir_vis = "in" if m_col.group(2) == "+" else "out"
                amt_vis = to_minor(m_col.group(3))
                cat_vis = self.normalize_category_name(m_col.group(4))
                desc_vis = _clean_visible_desc(m_col.group(5))
            else:
                m_pln = OP_LINE_PLAIN_RE.match(visible)
                if m_pln:
                    tilde_vis = bool(m_pln.group(1))
                    dir_vis = "in" if m_pln.group(2) == "+" else "out"
                    amt_vis = to_minor(m_pln.group(3))
                    rest_p = m_pln.group(4).strip()
                    cat_vis = ""
                    desc_vis = _clean_visible_desc(rest_p)
                    needs_rewrite = True
                else:
                    m_old = INLINE_OLD_OP_RE.match(visible)
                    if m_old:
                        try:
                            cur_date = datetime.strptime(m_old.group(1), "%d.%m.%Y").date()
                        except ValueError:
                            continue
                        tilde_vis = bool(m_old.group(2))
                        dir_vis = "in" if m_old.group(3) == "+" else "out"
                        amt_vis = to_minor(m_old.group(4))
                        rest_o = m_old.group(5).strip()
                        rc, rd = (rest_o.split(":", 1) if ":" in rest_o else ("", rest_o))
                        cat_vis = self.normalize_category_name(rc)
                        desc_vis = _clean_visible_desc(rd or rc)
                        needs_rewrite = True
                    else:
                        continue

            if dir_vis is None or amt_vis <= 0 or cur_date is None:
                continue

            d_iso = cur_date.isoformat()
            fp_base = f"{d_iso};{dir_vis};{amt_vis};{cat_vis.lower()};{_norm_fp_text(desc_vis)}"
            occ = occ_seen.get(fp_base, 0)
            occ_seen[fp_base] = occ + 1
            soft_k = f"{d_iso};{_norm_fp_text(desc_vis)}"

            meta = inline_tag or exact_meta.get(f"{fp_base}#{occ}")
            human_edited = False
            if meta is None and not in_archive and soft_k in soft_meta:
                meta = dict(soft_meta[soft_k])
                human_edited = True

            if meta and isinstance(meta, dict):
                eff_cat = cat_vis or self.normalize_category_name(str(meta.get("cat") or ""))
                tx = FinancialTx(
                    tx_id=str(meta["id"]), cash_date=d_iso,
                    accrual_ym=str(meta.get("acc") or d_iso[:7]),
                    direction=dir_vis, flow_type=meta["fl"], category=eff_cat,
                    sub_category=str(meta.get("sub") or ""),
                    expense_tier=str(meta.get("tier") or "base"),
                    amount_minor=amt_vis,
                    orig_amount_minor=amt_vis if human_edited else int(meta.get("oamt", amt_vis)),
                    orig_currency=self.profile.base_currency if human_edited else str(meta.get("ocur") or self.profile.base_currency),
                    status="superseded" if in_archive else ("estimated" if tilde_vis else ("confirmed" if human_edited else meta.get("st", "confirmed"))),
                    evidence_level="manual_entry" if human_edited else meta.get("ev", "manual_entry"),
                    source_id=str(meta.get("src") or ""), fiscal_key=meta.get("fk"),
                    split_group=meta.get("grp"), merchant=str(meta.get("m") or ""),
                    description=desc_vis or eff_cat, account=str(meta.get("ac") or "default"),
                    linked_category=str(meta.get("lcat") or ""),
                    supersedes_id=meta.get("sup"), superseded_by=meta.get("by"),
                )
                if human_edited:
                    needs_rewrite = True
                txs.append(tx)
            else:
                fl, cat_auto, sub_auto, tier_auto = self.classify(dir_vis, amt_vis, desc_vis, raw_cat=cat_vis)
                eff_cat = cat_vis if (cat_vis and fl not in ("income_passive", "transfer")) else cat_auto
                lhash = hashlib.sha1(f"{d_iso};{dir_vis};{amt_vis};{eff_cat};{_norm_fp_text(desc_vis)};{line_i}".encode("utf-8")).hexdigest()[:12]
                txs.append(FinancialTx(
                    tx_id=f"tx_{lhash}", cash_date=d_iso, accrual_ym=d_iso[:7],
                    direction=dir_vis, flow_type=fl, category=eff_cat, sub_category=sub_auto,
                    expense_tier=tier_auto, amount_minor=amt_vis, orig_amount_minor=amt_vis,
                    orig_currency=self.profile.base_currency,
                    status="superseded" if in_archive else ("estimated" if tilde_vis else "confirmed"),
                    evidence_level="manual_entry", source_id=f"md:{stem_label}:{lhash}",
                    description=desc_vis or eff_cat,
                ))
                needs_rewrite = True

        return txs, needs_rewrite

    def parse_month_markdown(self, year: int, month: int) -> tuple[list[FinancialTx], bool]:
        p = self.month_note_path(year, month)
        if not p.exists():
            return [], False
        return self.parse_markdown_text(p.read_text(encoding="utf-8-sig", errors="ignore"), year, month, p.stem)

    def write_month_markdown(
        self,
        year: int,
        month: int,
        txs: list[FinancialTx],
        ref_today: Optional[date] = None,
    ) -> tuple[Path, bool]:
        today = ref_today or date.today()
        p = self.month_note_path(year, month)
        raw_old = p.read_text(encoding="utf-8-sig", errors="ignore") if p.exists() else ""
        nl = "\r\n" if "\r\n" in raw_old else "\n"

        # Применяем авто-выделение [[вики-ссылок]] прямо к description перед записью и сохранением Sidecar
        if self.entity_linker is not None:
            for t in txs:
                if t.description:
                    t.description = self.entity_linker.link_description(t.description, flow_type=t.flow_type, category=t.category)

        active = [t for t in txs if t.status not in ("superseded", "void")]
        archived = [t for t in txs if t.status == "superseded"]

        m_start = date(year, month, 1)
        m_end = _first_day_next_month(year, month) - timedelta(days=1)

        by_date: dict[date, list[FinancialTx]] = {}
        week_stats: dict[tuple[date, date], dict[str, int]] = {}
        date_to_week: dict[date, tuple[date, date]] = {}

        for t in active:
            dt_v = date.fromisoformat(t.cash_date)
            by_date.setdefault(dt_v, []).append(t)
            w_mon = dt_v - timedelta(days=dt_v.weekday())
            w_sun = w_mon + timedelta(days=6)
            w_key = (max(w_mon, m_start), min(w_sun, m_end))
            date_to_week[dt_v] = w_key
            ws = week_stats.setdefault(w_key, {"inc": 0, "exp": 0, "cnt": 0, "close_ord": min(w_sun, m_end).toordinal()})
            ws["cnt"] += 1
            if t.direction == "in":
                ws["inc"] += int(t.amount_minor)
            else:
                ws["exp"] += int(t.amount_minor)

        lines: list[str] = ["[[Ежемесячный контроль движения средств]]", ""]
        if today >= _first_day_next_month(year, month) and active:
            inc_m = sum(t.amount_minor for t in active if t.direction == "in")
            exp_m = sum(t.amount_minor for t in active if t.direction == "out")
            bal_m = inc_m - exp_m
            bsgn = "+" if bal_m >= 0 else ""
            lines.append(
                f"📅 Итог за {MONTH_NAMES_NOM[month]} {year}: доходы +{fmt_minor(inc_m, self.profile.base_currency)} "
                f"/ расходы -{fmt_minor(exp_m, self.profile.base_currency)} "
                f"/ баланс {bsgn}{fmt_minor(bal_m, self.profile.base_currency)} (операций: {len(active)})"
            )
            lines.append("")

        emitted_weeks: set[tuple[date, date]] = set()
        for dt_v in sorted(by_date.keys(), reverse=True):
            w_key = date_to_week.get(dt_v)
            if w_key and w_key not in emitted_weeks:
                emitted_weeks.add(w_key)
                ws = week_stats[w_key]
                close_dt = date.fromordinal(ws["close_ord"])
                if today > close_dt and ws["cnt"] > 0:
                    ws_s, ws_e = w_key[0].strftime("%d.%m.%Y"), w_key[1].strftime("%d.%m.%Y")
                    parts_w: list[str] = []
                    if ws["inc"] > 0:
                        parts_w.append(f"доходы +{fmt_minor(ws['inc'], self.profile.base_currency)}")
                    if ws["exp"] > 0 or not parts_w:
                        parts_w.append(f"расходы -{fmt_minor(ws['exp'], self.profile.base_currency)}")
                    lines.append(f"📊 Итог за неделю ([[{ws_s}]] - [[{ws_e}]]): {', '.join(parts_w)}, операций: {ws['cnt']}")
                    lines.append("")

            lines.append(f"[[{dt_v.strftime('%d.%m.%Y')}]]")
            for t in sorted(by_date[dt_v], key=lambda x: (x.direction == "in", x.amount_minor, x.tx_id), reverse=True):
                lines.append(t.to_markdown_line(self.profile.base_currency, self.profile.wiki_link_categories, None))
            lines.append("")

        if archived:
            lines.append("## 🗂️ Архив сверенных оценок")
            for t in sorted(archived, key=lambda x: (x.cash_date, x.tx_id), reverse=True):
                lines.append(t.to_markdown_line(self.profile.base_currency, self.profile.wiki_link_categories, None))
            lines.append("")

        self._save_meta_month(year, month, txs)

        new_text = ensure_clickable_dates_in_md(nl.join(lines).rstrip() + nl)
        if new_text == raw_old:
            self.ensure_monthly_control_link(p)
            return p, False

        if p.exists():
            backup_file(p, tag="ssot_v33_month")
        atomic_write_text(p, new_text)
        self.ensure_monthly_control_link(p)
        return p, True

    def _neighbor_months(self, d: date) -> list[tuple[int, int]]:
        prev_d = d.replace(day=1) - timedelta(days=1)
        next_d = _first_day_next_month(d.year, d.month)
        return [(prev_d.year, prev_d.month), (d.year, d.month), (next_d.year, next_d.month)]

    def load_hitl_queue(self) -> list[dict[str, Any]]:
        if not self.hitl_path.exists():
            return []
        try:
            return list(json.loads(self.hitl_path.read_text(encoding="utf-8-sig")))
        except Exception:
            return []

    def _save_hitl_queue(self, items: list[dict[str, Any]]) -> None:
        self.handoff_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.hitl_path, json.dumps(items, ensure_ascii=False, indent=2) + "\n")

    def ingest_to_monthly_ledger(
        self,
        cash_date: date,
        direction: Direction,
        amount: Any,
        description: str,
        source_id: str,
        evidence_level: EvidenceLevel,
        orig_amount: Optional[Any] = None,
        orig_currency: Optional[str] = None,
        fiscal_key: Optional[str] = None,
        split_group: Optional[str] = None,
        merchant: str = "",
        accrual_ym: Optional[str] = None,
        linked_category: str = "",
        explicit_flow: Optional[FlowType] = None,
        explicit_category: Optional[str] = None,
        ref_today: Optional[date] = None,
    ) -> IngestResult:
        amt_minor = to_minor(amount)
        o_minor = to_minor(orig_amount) if orig_amount is not None else amt_minor
        o_curr = orig_currency or self.profile.base_currency
        if amt_minor <= 0:
            raise ValueError("Сумма транзакции должна быть > 0")

        with self.lock():
            ym_list = self._neighbor_months(cash_date)
            buckets = {ym: self.parse_month_markdown(ym[0], ym[1])[0] for ym in ym_list}
            window_txs = [t for m_list in buckets.values() for t in m_list]

            for ex in window_txs:
                if fiscal_key and ex.fiscal_key == fiscal_key:
                    return IngestResult("duplicate_skipped", tx=ex, reason="exact_fiscal_key")
                if source_id and ex.source_id == source_id:
                    return IngestResult("duplicate_skipped", tx=ex, reason="exact_source_id")

            fl, cat, sub, tier = self.classify(
                direction, amt_minor, description, merchant=merchant,
                explicit_flow=explicit_flow, explicit_category=explicit_category,
            )
            eff_st: TxStatus = (
                "estimated" if evidence_level == "estimate_voice"
                else ("reconciled" if evidence_level in ("fiscal_receipt", "bank_export") else "confirmed")
            )
            new_tx = FinancialTx(
                tx_id=f"tx_{uuid.uuid4().hex[:12]}", cash_date=cash_date.isoformat(),
                accrual_ym=accrual_ym or cash_date.strftime("%Y-%m"), direction=direction,
                flow_type=fl, category=cat, sub_category=sub, expense_tier=tier,
                amount_minor=amt_minor, orig_amount_minor=o_minor, orig_currency=o_curr,
                status=eff_st, evidence_level=evidence_level, source_id=source_id,
                fiscal_key=fiscal_key, split_group=split_group, merchant=merchant.strip(),
                description=_clean_visible_desc(description) or cat, linked_category=linked_category,
            )

            if EVIDENCE_WEIGHT[evidence_level] >= EVIDENCE_WEIGHT["bank_export"]:
                cands: list[tuple[FinancialTx, float, float]] = []
                for ex in window_txs:
                    if ex.status not in ("estimated", "confirmed") or ex.direction != new_tx.direction:
                        continue
                    if EVIDENCE_WEIGHT.get(ex.evidence_level, 0) >= EVIDENCE_WEIGHT[evidence_level]:
                        continue
                    day_diff = abs((cash_date - date.fromisoformat(ex.cash_date)).days)
                    if day_diff > self.profile.reconcile_window_days:
                        continue
                    pct_diff = abs(new_tx.amount_minor - ex.amount_minor) / max(new_tx.amount_minor, ex.amount_minor)
                    if pct_diff > self.profile.hitl_tolerance_pct:
                        continue
                    d_sc = max(0.0, 1.0 - day_diff / (self.profile.reconcile_window_days + 1))
                    a_sc = max(0.0, 1.0 - pct_diff / max(self.profile.hitl_tolerance_pct, 0.01))
                    cm = 1.0 if (ex.category == new_tx.category or (new_tx.merchant and ex.merchant.lower() == new_tx.merchant.lower())) else 0.0
                    eb = 0.15 if ex.status == "estimated" else 0.0
                    score = round(min(1.0, 0.35 * d_sc + 0.35 * a_sc + 0.30 * cm + eb), 3)
                    if score >= self.profile.min_hitl_score:
                        cands.append((ex, score, pct_diff))

                cands.sort(key=lambda x: x[1], reverse=True)
                if cands:
                    best_ex, best_sc, pct_diff = cands[0]
                    tie = len(cands) > 1 and (best_sc - cands[1][1]) < 0.15
                    if (not tie) and pct_diff <= self.profile.auto_reconcile_tolerance_pct and best_sc >= 0.70:
                        best_ex.status, best_ex.superseded_by = "superseded", new_tx.tx_id
                        new_tx.supersedes_id, new_tx.status = best_ex.tx_id, "reconciled"
                        cur_ym = (cash_date.year, cash_date.month)
                        ex_d = date.fromisoformat(best_ex.cash_date)
                        ex_ym = (ex_d.year, ex_d.month)
                        buckets[cur_ym].append(new_tx)
                        self.write_month_markdown(cur_ym[0], cur_ym[1], buckets[cur_ym], ref_today=ref_today)
                        if ex_ym != cur_ym:
                            self.write_month_markdown(ex_ym[0], ex_ym[1], buckets[ex_ym], ref_today=ref_today)
                        return IngestResult("auto_reconciled", tx=new_tx, replaced_tx=best_ex, reason=f"diff_{pct_diff:.1%}")

                    hitl = PendingHITLItem(
                        hitl_id=f"hitl_{uuid.uuid4().hex[:8]}", incoming_tx=asdict(new_tx),
                        candidate_tx_id=best_ex.tx_id,
                        candidate_summary=f"{best_ex.cash_date} {'~' if best_ex.status == 'estimated' else ''}{fmt_minor(best_ex.amount_minor, self.profile.base_currency)} ({best_ex.category}: {clean_for_telegram(best_ex.description, max_len=50)})",
                        reason=f"variance_{pct_diff:.1%}", score=best_sc,
                    )
                    q = self.load_hitl_queue()
                    q.append(asdict(hitl))
                    self._save_hitl_queue(q)
                    return IngestResult("queued_hitl", tx=new_tx, replaced_tx=best_ex, hitl_item=hitl, reason=hitl.reason)

            cur_ym = (cash_date.year, cash_date.month)
            buckets[cur_ym].append(new_tx)
            self.write_month_markdown(cur_ym[0], cur_ym[1], buckets[cur_ym], ref_today=ref_today)
            return IngestResult("inserted", tx=new_tx, reason="new_transaction")

    def resolve_hitl(self, hitl_id: str, decision: Literal["replace", "keep_both", "drop"], ref_today: Optional[date] = None) -> str:
        with self.lock():
            q = self.load_hitl_queue()
            target = next((x for x in q if x.get("hitl_id") == hitl_id), None)
            if not target:
                return "Не найден элемент HITL (возможно, уже обработан)."
            self._save_hitl_queue([x for x in q if x.get("hitl_id") != hitl_id])
            if decision == "drop":
                return f"resolved:drop:{hitl_id}"

            inc = FinancialTx(**target["incoming_tx"])
            inc_d = date.fromisoformat(inc.cash_date)
            buckets = {ym: self.parse_month_markdown(ym[0], ym[1])[0] for ym in self._neighbor_months(inc_d)}
            if decision == "replace":
                for ym, txs in buckets.items():
                    for ex in txs:
                        if ex.tx_id == target["candidate_tx_id"]:
                            ex.status, ex.superseded_by = "superseded", inc.tx_id
                            inc.supersedes_id, inc.status = ex.tx_id, "reconciled"
                            self.write_month_markdown(ym[0], ym[1], txs, ref_today=ref_today)
                            break

            cur_ym = (inc_d.year, inc_d.month)
            buckets[cur_ym].append(inc)
            self.write_month_markdown(cur_ym[0], cur_ym[1], buckets[cur_ym], ref_today=ref_today)
            return f"resolved:{decision}:{inc.tx_id}"

    def load_verified_range(self, start_d: date, end_d: date, persist_human_edits: bool = True) -> list[FinancialTx]:
        out: list[FinancialTx] = []
        y, m = start_d.year, start_d.month
        while (y, m) <= (end_d.year, end_d.month):
            m_txs, needs_rw = self.parse_month_markdown(y, m)
            if needs_rw and persist_human_edits:
                with self.lock():
                    self.write_month_markdown(y, m, m_txs)
            for t in m_txs:
                if t.status not in ("superseded", "void") and start_d <= date.fromisoformat(t.cash_date) <= end_d:
                    out.append(t)
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return sorted(out, key=lambda x: (x.cash_date, x.direction == "in", x.amount_minor), reverse=True)

    def compute_verified_analytics(self, start_d: date, end_d: date) -> dict[str, Any]:
        txs = self.load_verified_range(start_d, end_d)
        inc_active = sum(t.amount_minor for t in txs if t.flow_type == "income_active")
        inc_passive = sum(t.amount_minor for t in txs if t.flow_type == "income_passive")
        gross_exp = sum(t.amount_minor for t in txs if t.flow_type == "expense")
        refunds = sum(t.amount_minor for t in txs if t.flow_type == "refund")
        tr_in = sum(t.amount_minor for t in txs if t.flow_type == "transfer" and t.direction == "in")
        tr_out = sum(t.amount_minor for t in txs if t.flow_type == "transfer" and t.direction == "out")

        exp_by_cat: dict[str, int] = {}
        for t in txs:
            if t.flow_type == "expense":
                exp_by_cat[t.category] = exp_by_cat.get(t.category, 0) + t.amount_minor
        for t in txs:
            if t.flow_type == "refund" and t.linked_category:
                exp_by_cat[t.linked_category] = max(0, exp_by_cat.get(t.linked_category, 0) - t.amount_minor)

        net_exp = max(0, gross_exp - refunds)
        true_income = inc_active + inc_passive
        true_savings = true_income - net_exp
        net_cashflow = (true_income + refunds + tr_in) - (gross_exp + tr_out)
        assert net_cashflow == (true_savings + tr_in - tr_out), "Нарушен бухгалтерский инвариант SSOT v3.3!"

        return {
            "txs": txs, "count": len(txs), "estimated_count": sum(1 for t in txs if t.status == "estimated"),
            "income_active": inc_active, "income_passive": inc_passive, "true_income": true_income,
            "gross_expense": gross_exp, "refunds": refunds, "net_expense": net_exp,
            "transfers_in": tr_in, "transfers_out": tr_out, "true_savings": true_savings,
            "net_cashflow": net_cashflow, "exp_by_cat": exp_by_cat,
        }
