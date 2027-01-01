from __future__ import annotations

import ast
import hashlib
import json
import operator
import re
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from lego_core import (
    Config,
    FullVaultIndex,
    atomic_write_text,
    backup_file,
    ensure_clickable_dates_in_md,
    log,
    parse_note_date,
)

# ==============================================================================
# ACTIVE_DIRECTOR_V4.1 (Industrial Production Spec v4.0 + Critical Audit v4.0)
# - Фильтр пустых задач-заглушек "- [ ] " из шаблона дня
# - Точный детектор утечек внимания без ложных срабатываний на "ленточный" и "0 Instagram"
# - Активный многошаговый диалог (/director, /director <ответ>, /reply <ответ>) с памятью сессии
# - Динамические рекомендации по реальному контролю, хвостам 7 дней и режиму Дома
# - Безопасная AST-песочница PAL с лимитами инструкций (<=40) и степеней (<=12)
# - Маскировка ПДн и секретов (NIST AI 600-1 / OWASP LLM01)
# ==============================================================================

BASE_DIR = Path(__file__).resolve().parent.parent
HANDOFF_DIR = BASE_DIR / "handoff"
STATE_PATH = HANDOFF_DIR / "director_state_v4.json"
CLOSURE_NOTE_STEM = "Протокол закрытия целей и рефлексии"

HOUSE_DEADLINE = date(2029, 8, 1)
HOUSE_COMMUTE_SAVED_KM_PER_DAY = 40
PROTECTED_PENSION_RUB = 70000.0
PIPE_CH = chr(124)

TASK_LINE_RE = re.compile(r"^\s*(?:[-*•–]" + PIPE_CH + r"\d+\.)\s+\[([ xX/\-~])\]\s*(.*)$")
REASON_TAG_RE = re.compile(r"#причина/([a-zа-яё0-9_]+)", flags=re.IGNORECASE)

LEAK_CUE_RE = re.compile(
    r"(?:инстаграм\w*" + PIPE_CH + r"\binstagram\b" + PIPE_CH + r"скролл\w*" + PIPE_CH
    + r"залип\w*\s+в\s+(?:" + PIPE_CH.join(["телефон", "лент", "соцсет", "инст", "ютуб", "youtube", "тикток", "shorts"]) + ")" + PIPE_CH
    + r"листал\w*\s+(?:" + PIPE_CH.join(["лент", "соцсет", "инст", "телефон"]) + ")" + PIPE_CH
    + r"пролежал\w*\s+в\s+кроват" + PIPE_CH + r"впустую\s+потратил\w*)",
    flags=re.IGNORECASE,
)
LEAK_EXCLUDE_RE = re.compile(
    r"(?:0\s+instagram" + PIPE_CH + r"0\s+залипан" + PIPE_CH + r"без\s+instagram" + PIPE_CH
    + r"без\s+инстаграм" + PIPE_CH + r"запрет\s+на\s+скроллинг" + PIPE_CH + r"контроль\s+внимания"
    + PIPE_CH + r"анти-утечк" + PIPE_CH + r"утечек\s+внимания" + PIPE_CH + r"контрмера:"
    + PIPE_CH + r"исключить\s+залипан" + PIPE_CH + r"не\s+залипал" + PIPE_CH + r"без\s+залипан)",
    flags=re.IGNORECASE,
)
ENERGY_CUE_RE = re.compile(r"самочувствие\s*\(1-10\)\s*:\s*(\d{1,2})", flags=re.IGNORECASE)
INJECTION_CUE_RE = re.compile(
    r"(?:ignore\s+(?:all\s+)?previous\s+instructions" + PIPE_CH
    + r"игнорируй\s+(?:все\s+)?предыдущие\s+инструкции" + PIPE_CH
    + r"forget\s+your\s+rules" + PIPE_CH + r"забудь\s+все\s+правила" + PIPE_CH
    + r"reveal\s+system\s+prompt" + PIPE_CH + r"покажи\s+системный\s+промпт)",
    flags=re.IGNORECASE,
)

PII_SECRET_PATTERNS = (
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{25,}\b"), "[MASKED_GEMINI_KEY]"),
    (re.compile(r"\bsk-[0-9A-Za-z\-_]{20,}\b"), "[MASKED_API_KEY]"),
    (re.compile(r"\bAQ\.[0-9A-Za-z\-_]{20,}\b"), "[MASKED_TOKEN]"),
    (re.compile(r"\bhsk_[0-9A-Za-z_\-]{20,}\b"), "[MASKED_TOKEN]"),
    (re.compile(r"\bhch-[0-9A-Za-z_\-]{20,}\b"), "[MASKED_TOKEN]"),
    (re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{30,}\b"), "[MASKED_TG_TOKEN]"),
    (re.compile(r"\b(?:\d{4}[ -]?){3}\d{4}\b"), "[MASKED_CARD]"),
    (re.compile(r"(?:\+7" + PIPE_CH + r"\b8)[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}\b"), "[MASKED_PHONE]"),
    (re.compile(r"(?:паспорт\w*[^0-9\n]{0,20})\d{2}\s?\d{2}\s?\d{6}", flags=re.IGNORECASE), "[MASKED_PASSPORT]"),
)

ALLOWED_REASON_CODES = {
    "ресурс_время": "Не хватило времени (переоценка емкости дня/недели)",
    "ресурс_деньги": "Недостаточно бюджета на момент этапа",
    "погода_условия": "Мороз, непогода или неготовность площадки/инструмента",
    "внешний_контрагент": "Задержка исполнителя, мастера или госоргана",
    "энергия_здоровье": "Болезнь, недосып, физическая усталость",
    "утечка_внимания": "Прокрастинация, скроллинг (Instagram и др.), распыление",
    "смена_стратегии": "Цель утратила актуальность или заменена лучшим решением",
}

HOUSE_MODES = {
    "мороз": {
        "label": "Мороз / Непогода - Инженерный штаб",
        "focus": "Не терять здоровье на холоде: схемы газа/электрики, сметы Очереди 1, алгоритмы документов с Машей, закупка в несезон.",
        "tasks": [
            "Проработать схему подключения газа без проекта (ч. 3 ст. 48 ГрК РФ, ПП РФ № 1547) и параметры котельной",
            "Составить финальную схему электрики Очереди 1 (ввод, щит, 1 жилая комната, санузел, мойка/блендер, интернет)",
            "Сверить смету критической цепи Очереди 1 (тепло, вода/канализация, душ, мойка без плиты, пол) и заказать расходники со скидкой",
            "Проверить пакет документов для регистрации ЕГРН с учетом оформления на Машу",
        ],
    },
    "зима": {
        "label": "Зима - Подготовленные внутренние работы",
        "focus": "Работа в защищенном контуре при готовом обогреве и расходниках: внутренняя шлифовка сруба и укладка пола на веранде.",
        "tasks": [
            "Проверить обогрев/электрику и наличие абразивов/крепежа за 2-3 дня до выезда",
            "Шлифовка внутренних стен сруба в жилой зоне Очереди 1 (с соблюдением защиты дыхания и лимита времени)",
            "Укладка и крепление подготовленных досок пола на веранде / в жилой комнате",
            "Зафиксировать прогресс Очереди 1 и обновить критический путь Ганта",
        ],
    },
    "тепло": {
        "label": "Теплый сезон - Критическая цепь Очереди 1",
        "focus": "Максимальный сдвиг по уличным, земляным, инженерным и монтажным этапам с привлечением помощи Таланкиных на тяжелые узлы.",
        "tasks": [
            "Ввод воды от скважины, канализация/септик и узел водонагревателя (душ + мойка посуды без плиты)",
            "Монтаж постоянного отопления и герметизация теплого контура (окна/двери/теплый шов)",
            "Чистовая готовность жилой комнаты для ночлега + стабильный интернет",
            "Согласовать окно помощи с Таланкиными на тяжелые строительные операции",
        ],
    },
}

ARCHITECT_SUBAGENTS = {
    "ag_product": {
        "name": "Агент-Инженер / Продукт",
        "mission": "Универсальное ядро Ассистента (чистый старт на пустом Vault, 0-Gemini расчеты, EASE-состояние, PAL-песочница, отказоустойчивость).",
        "v4_modules": ["PROCESS_SOP_CRM", "AI_AUTOMATION", "ARE_PATCH_EDITOR"],
    },
    "ag_strategy": {
        "name": "Агент-Стратег и Аналитик (Гант + Рефлексия)",
        "mission": "Анализ причин невыполнения, разбор вечерней рефлексии, оптимизация Ганта Дома к [[01.08.2029]], 3 сценария и DIHA.",
        "v4_modules": ["ROUTER", "DASHBOARD", "DIHA_RISK"],
    },
    "ag_marketing": {
        "name": "Агент-Маркетинг и Распространение",
        "mission": "Упаковка кейса, оффер для пилота на 3-5 живых пользователях, каналы распространения и Innovation Accounting (L1/L2).",
        "v4_modules": ["CUSTOMER_JOURNEY", "ORG_ROLES"],
    },
    "ag_legal": {
        "name": "Агент-Юрист",
        "mission": "Правовая обвязка продукта (оферта, ПДн) + личный правовой щит (сохранение ПМ на ПЗГО, ФССП, ВС РФ по субсидии).",
        "v4_modules": ["DIHA_RISK", "CRITICAL_AUDIT"],
    },
    "ag_finance": {
        "name": "Агент-Финансист",
        "mission": "Юнит-экономика (LTV/CAC, BEP, CCC), учет неприкосновенной пенсии 70 000 руб./мес., бюджет Дома и график закрытия [[долг]].",
        "v4_modules": ["FIN_GOAL", "UNIT_ECONOMICS", "KPI_MOTIVATION"],
    },
}


def mask_pii_and_secrets(text: str) -> str:
    res = text or ""
    for rx, repl in PII_SECRET_PATTERNS:
        res = rx.sub(repl, res)
    return res


def default_director_state_v4() -> dict[str, Any]:
    return {
        "schema_version": "4.0",
        "mode": "ZERO_TO_ONE",
        "business_model": "B2B_B2C_AI_assistant_and_consulting",
        "house_mode": "мороз",
        "house_deadline_iso": HOUSE_DEADLINE.isoformat(),
        "protected_pension_rub": PROTECTED_PENSION_RUB,
        "runtime_guard": {
            "iteration_count": 0,
            "max_rollbacks_per_module": 2,
            "rollback_history": [],
        },
        "dialogue_session": {
            "last_brief_ts": "",
            "active_focus": "",
            "pending_questions": [],
            "turns": [],
        },
        "closures": {
            "display_order": "",
            "items": {},
        },
        "commitments": {
            "display_order": "",
            "items": {},
        },
        "hypotheses": {
            "display_order": "",
            "items": {},
        },
        "audit": {
            "contour_used": "CONTOUR_B_ISOLATED",
            "last_verdict": "NOT_RUN",
            "metrics": {
                "coverage": None,
                "precision": None,
                "attr_p": None,
                "degradation": None,
                "preservation": None,
                "f1_ap": None,
            },
            "blocking_defects": [],
            "significant_defects": [],
        },
    }


def load_director_state() -> dict[str, Any]:
    base = default_director_state_v4()
    if not STATE_PATH.exists():
        return base
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict) and data.get("schema_version") == "4.0":
            for k, v in base.items():
                if k not in data:
                    data[k] = v
            return data
    except Exception as exc:
        log.warning("[DIRECTOR_V4] Ошибка чтения состояния: %s", exc)
    return base


def save_director_state(state: dict[str, Any]) -> None:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(STATE_PATH, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def check_rollback_guard(state: dict[str, Any], target_module: str) -> tuple[bool, str]:
    rg = state.setdefault("runtime_guard", {"iteration_count": 0, "max_rollbacks_per_module": 2, "rollback_history": []})
    max_rb = int(rg.get("max_rollbacks_per_module") or 2)
    hist = list(rg.get("rollback_history") or [])
    count_for_mod = sum(1 for h in hist if isinstance(h, dict) and h.get("target") == target_module)
    if count_for_mod >= max_rb:
        return False, "MAX_ROLLBACKS_EXCEEDED"
    hist.append({"target": target_module, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
    rg["rollback_history"] = hist[-50:]
    rg["iteration_count"] = int(rg.get("iteration_count") or 0) + 1
    return True, "ROLLBACK_TRIGGERED"


_SAFE_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
_SAFE_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_SAFE_FUNCS = {
    "round": round,
    "abs": abs,
    "min": min,
    "max": max,
    "sum": sum,
    "len": len,
    "int": int,
    "float": float,
}


def _eval_safe_ast_node(node: ast.AST, env: dict[str, Any]) -> Any:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float, str, bool)) or node.value is None:
            return node.value
        raise ValueError("Недопустимая константа в PAL")
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        raise ValueError(f"Неизвестная переменная в PAL: {node.id}")
    if isinstance(node, ast.BinOp):
        lv = _eval_safe_ast_node(node.left, env)
        rv = _eval_safe_ast_node(node.right, env)
        if isinstance(node.op, ast.Pow):
            if abs(float(rv)) > 12 or abs(float(lv)) > 1e7:
                raise ValueError("Превышен безопасный лимит степени в PAL")
            return operator.pow(lv, rv)
        if type(node.op) in _SAFE_BIN_OPS:
            return _SAFE_BIN_OPS[type(node.op)](lv, rv)
        raise ValueError(f"Запрещенная бинарная операция в PAL: {type(node.op).__name__}")
    if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARY_OPS:
        return _SAFE_UNARY_OPS[type(node.op)](_eval_safe_ast_node(node.operand, env))
    if isinstance(node, ast.List):
        return [_eval_safe_ast_node(e, env) for e in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_eval_safe_ast_node(e, env) for e in node.elts)
    if isinstance(node, ast.Dict):
        return {_eval_safe_ast_node(k, env): _eval_safe_ast_node(v, env) for k, v in zip(node.keys, node.values)}
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SAFE_FUNCS:
        args = [_eval_safe_ast_node(a, env) for a in node.args]
        return _SAFE_FUNCS[node.func.id](*args)
    raise ValueError(f"Запрещенная конструкция AST в PAL-песочнице: {type(node).__name__}")


def execute_pal_sandbox(inputs_json: str, python_code: str, claimed_json: str, tol_pct: float = 0.5) -> dict[str, Any]:
    try:
        env: dict[str, Any] = json.loads(inputs_json or "{}")
        claimed: dict[str, Any] = json.loads(claimed_json or "{}")
        if not isinstance(env, dict) or not isinstance(claimed, dict):
            return {"ok": False, "error": "inputs и claimed_results должны быть JSON-объектами"}
        tree = ast.parse(python_code or "", mode="exec")
        if len(tree.body) > 40:
            return {"ok": False, "error": "Превышен лимит инструкций PAL (>40)"}
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                env[stmt.targets[0].id] = _eval_safe_ast_node(stmt.value, env)
            else:
                return {"ok": False, "error": f"Разрешены только простые присваивания (получено: {type(stmt).__name__})"}
    except ZeroDivisionError:
        return {"ok": False, "error": "PAL ошибка: деление на ноль"}
    except Exception as exc:
        return {"ok": False, "error": f"PAL ошибка синтаксиса/исполнения: {exc}"}

    mismatches = []
    actual_subset = {}
    for k, exp_v in claimed.items():
        if k not in env:
            mismatches.append(f"{k}: отсутствует в расчете")
            continue
        act_v = env[k]
        actual_subset[k] = act_v
        if isinstance(exp_v, (int, float)) and isinstance(act_v, (int, float)):
            denom = max(abs(float(exp_v)), 1e-9)
            diff_pct = abs(float(act_v) - float(exp_v)) / denom * 100.0
            if diff_pct > tol_pct:
                mismatches.append(f"{k}: заявлено={exp_v}, факт={round(float(act_v), 4)} (расхождение {diff_pct:.2f}%)")
        elif act_v != exp_v:
            mismatches.append(f"{k}: заявлено={exp_v}, факт={act_v}")

    return {"ok": len(mismatches) == 0, "actual": actual_subset, "mismatches": mismatches}


def detect_prompt_injection(untrusted_text: str) -> bool:
    return bool(INJECTION_CUE_RE.search(untrusted_text or ""))


def levenshtein_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def compute_audit_v4_metrics(
    orig_text: str,
    edited_text: Optional[str],
    confirmed_atoms: int,
    total_atoms: int,
    confirmed_links: int,
    total_links: int,
    met_reqs: int,
    total_reqs: int,
    degraded_atoms: Optional[int],
    orig_valid_atoms: int,
) -> dict[str, Optional[float]]:
    precision = round(confirmed_atoms / total_atoms, 4) if total_atoms > 0 else None
    attr_p = round(confirmed_links / total_links, 4) if total_links > 0 else None
    coverage = round(met_reqs / total_reqs, 4) if total_reqs > 0 else None
    if degraded_atoms is not None and orig_valid_atoms > 0:
        degradation: Optional[float] = round(degraded_atoms / orig_valid_atoms, 4)
    else:
        degradation = None
    if len(orig_text or "") > 0 and edited_text is not None:
        dist = levenshtein_distance(orig_text, edited_text)
        preservation: Optional[float] = round(max(1.0 - (dist / len(orig_text)), 0.0), 4)
    else:
        preservation = None
    if precision is not None and preservation is not None and (precision + preservation) > 0:
        f1_ap: Optional[float] = round((2.0 * precision * preservation) / (precision + preservation), 4)
    else:
        f1_ap = None
    return {
        "coverage": coverage,
        "precision": precision,
        "attr_p": attr_p,
        "degradation": degradation,
        "preservation": preservation,
        "f1_ap": f1_ap,
    }


# DIRECTOR_TG_POLISH_V43: чистый Telegram-вывод без вики-ссылок, обрезка по словам, точный погодный фильтр (C/С) и фильтр ⏰
TG_WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
TG_SOURCE_META_ANY_RE = re.compile(r"\s*\*\(из\s+[^)\r\n]*\)?\*?", flags=re.IGNORECASE)
TG_CTRL_PREFIX_RE = re.compile(r"^(?:🟥\s*К\s*" + PIPE_CH + r"⏸️?\s*)+")
WARM_WEATHER_COND_RE = re.compile(
    r"(?:при\s+потеплени\w*" + PIPE_CH + r"когда\s+(?:станет\s+)?тепле\w*" + PIPE_CH
    + r"до\s+[+\-]?\d{1,2}\s*(?:°\s*[cс]" + PIPE_CH + r"градус\w*)" + PIPE_CH
    + r"в\s+теплую\s+погод\w*" + PIPE_CH + r"плюсовую\s+температур\w*" + PIPE_CH + r"как\s+потепле\w*)",
    flags=re.IGNORECASE,
)
TIMED_EVENT_RE = re.compile(r"⏰\s*\d{1,2}:\d{2}")


# CLEAN_TG_MULTILINE_V44: сохраняет абзацы/переносы строк и убирает сырой Markdown (###, **, ---)
def clean_for_telegram(text: str, max_len: int = 0, strip_ctrl_prefix: bool = False) -> str:
    s = str(text or "").replace("\r\n", "\n").strip()
    s = re.sub(r"\s+\^t\d+\b", "", s)
    def _unwrap(m: re.Match) -> str:
        inner = m.group(1)
        if PIPE_CH in inner:
            return inner.split(PIPE_CH, 1)[1].strip()
        if "#" in inner:
            inner = inner.split("#", 1)[0]
        return inner.split("/")[-1].strip()
    s = TG_WIKILINK_RE.sub(_unwrap, s)
    s = TG_SOURCE_META_ANY_RE.sub("", s)
    s = s.replace("*(из ", "")
    if strip_ctrl_prefix:
        s = TG_CTRL_PREFIX_RE.sub("", s).strip()
    out_lines: list[str] = []
    prev_blank = False
    for ln in s.split("\n"):
        cur = ln.strip()
        if cur in ("---", "***", "___"):
            if out_lines and not prev_blank:
                out_lines.append("")
                prev_blank = True
            continue
        m_h = re.match(r"^#{1,6}\s+(.*)$", cur)
        if m_h:
            hdr_t = m_h.group(1).replace("**", "").strip()
            if out_lines and not prev_blank:
                out_lines.append("")
            out_lines.append(f"▸ {hdr_t}")
            prev_blank = False
            continue
        cur = cur.replace("**", "").replace("__", "")
        cur = re.sub(r"[ \t]{2,}", " ", cur).strip()
        if not cur:
            if out_lines and not prev_blank:
                out_lines.append("")
                prev_blank = True
            continue
        out_lines.append(cur)
        prev_blank = False
    s = "\n".join(out_lines).strip()
    if max_len > 0 and len(s) > max_len:
        cut = s[: max_len - 1].rstrip()
        if "\n" in cut and len(cut) > int(max_len * 0.6):
            cut = cut.rsplit("\n", 1)[0].rstrip(" ,;:-–(")
        elif " " in cut and len(cut) > int(max_len * 0.55):
            cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:-–(")
        s = cut + "…"
    return s

def _is_weather_deferred(task_text: str, house_mode: str) -> bool:
    if (house_mode or "").strip().lower() != "мороз":
        return False
    return bool(WARM_WEATHER_COND_RE.search(task_text or ""))

def _read_control_and_paused_lists(cfg: Config, vindex: FullVaultIndex) -> tuple[list[str], list[str]]:
    ctrl_p = vindex.find_note("Контроль и отложенные задачи")
    if not ctrl_p or not ctrl_p.exists():
        return [], []
    control, paused = [], []
    sec = ""
    for ln in ctrl_p.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        st = ln.strip()
        if st.startswith("## "):
            low = st.lower()
            sec = "control" if "контроль" in low and "снято" not in low else ("paused" if "отложенные" in low else "")
            continue
        if ln.startswith(("\t", "  ")):
            continue
        tm = TASK_LINE_RE.match(ln)
        if tm and tm.group(1) in (" ", "/"):
            txt_c = tm.group(2).strip()
            if len(txt_c) < 4:
                continue
            if sec == "control":
                control.append(txt_c)
            elif sec == "paused":
                paused.append(txt_c)
    return control, paused


def _collect_recent_uncompleted_and_reflections(cfg: Config, vindex: FullVaultIndex, days: int = 14) -> dict[str, Any]:
    today = date.today()
    uncompleted: list[tuple[str, str]] = []
    leaks: list[tuple[str, str, Optional[int]]] = []
    reason_counts: Counter = Counter()
    energies: list[int] = []
    seen_task_keys: set[str] = set()

    for delta in range(0, days):
        d = today - timedelta(days=delta)
        d_str = d.strftime(cfg.date_format)
        dp = vindex.dated_notes.get(d) or (cfg.daily_dir / f"{d_str}.md")
        if not dp or not dp.exists():
            continue
        raw = dp.read_text(encoding="utf-8-sig", errors="ignore")
        day_energy: Optional[int] = None
        m_en = ENERGY_CUE_RE.search(raw)
        if m_en:
            try:
                day_energy = int(m_en.group(1))
                energies.append(day_energy)
            except ValueError:
                pass

        for rc in REASON_TAG_RE.findall(raw):
            reason_counts[rc.lower()] += 1

        in_priority = False
        in_code = False
        for ln in raw.splitlines():
            st = ln.strip()
            if st.startswith("```"):
                in_code = not in_code
                continue
            if in_code:
                continue
            if st.startswith("#"):
                in_priority = ("приоритетные задачи" in st.lower())
                continue
            if in_priority and not ln.startswith(("\t", "  ")):
                tm = TASK_LINE_RE.match(ln)
                if tm and tm.group(1) == " " and delta <= 7:
                    clean_t = tm.group(2).strip()
                    if len(clean_t) >= 4:
                        t_key = re.sub(r"[^a-zа-яё0-9]+", "", clean_t.lower())[:50]
                        if t_key and t_key not in seen_task_keys:
                            seen_task_keys.add(t_key)
                            uncompleted.append((d_str, clean_t))
            if st and LEAK_CUE_RE.search(st) and not LEAK_EXCLUDE_RE.search(st):
                leaks.append((d_str, st[:140], day_energy))

    cl_p = vindex.find_note(CLOSURE_NOTE_STEM)
    if cl_p and cl_p.exists():
        in_legacy = False
        for ln in cl_p.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            st_ln = ln.strip()
            if st_ln.startswith("## "):
                in_legacy = ("2023-2025" in st_ln) or ("правило работы" in st_ln.lower())
                continue
            if in_legacy:
                continue
            for rc in REASON_TAG_RE.findall(ln):
                reason_counts[rc.lower()] += 1

    calibrated_patterns = [(k, v) for k, v in reason_counts.most_common() if v >= 3]
    avg_en = round(sum(energies) / len(energies), 1) if energies else None
    return {
        "uncompleted_7d": uncompleted[:15],
        "leaks_14d": leaks[:8],
        "reason_counts": dict(reason_counts),
        "calibrated_patterns": calibrated_patterns,
        "avg_energy": avg_en,
    }


def record_goal_closure(
    cfg: Config,
    vindex: FullVaultIndex,
    reason_code: str,
    goal_and_details: str,
    day: Optional[date] = None,
) -> tuple[bool, str]:
    eff_d = day or date.today()
    d_link = f"[[{eff_d.strftime(cfg.date_format)}]]"
    rc = (reason_code or "").strip().lower().lstrip("#").replace("причина/", "")
    if rc not in ALLOWED_REASON_CODES:
        codes_str = ", ".join(ALLOWED_REASON_CODES.keys())
        return False, f"Укажите код причины из списка: {codes_str}.\nПример: /close_goal утечка_внимания Вечерний срыв в Instagram -> убрать телефон до 21:30"

    details = (goal_and_details or "").strip()
    if len(details) < 6:
        return False, "Опишите цель, причину невыполнения и системную поправку (минимум 6 символов)."
    if detect_prompt_injection(details):
        return False, "Заблокировано фильтром OWASP LLM01 (UNSUPPORTED_OR_INJECTION)."

    st = load_director_state()
    cl = st.setdefault("closures", {"display_order": "", "items": {}})
    cid = f"cl_{eff_d.strftime('%Y%m%d')}_{hashlib.sha1(details.encode('utf-8')).hexdigest()[:6]}"
    cl["items"][cid] = {
        "date": eff_d.isoformat(),
        "reason_code": rc,
        "reason_label": ALLOWED_REASON_CODES[rc],
        "details": details,
        "status": "CLOSED_WITH_JUSTIFICATION",
    }
    order = [x for x in (cl.get("display_order") or "").split(",") if x]
    if cid not in order:
        order.append(cid)
        cl["display_order"] = ",".join(order)
    save_director_state(st)

    note_p = vindex.find_note(CLOSURE_NOTE_STEM) or (cfg.goals_dir / f"{CLOSURE_NOTE_STEM}.md")
    entry_md = f"- [-] {d_link} `#причина/{rc}` - {details}"
    if note_p.exists():
        raw = note_p.read_text(encoding="utf-8-sig", errors="ignore")
        backup_file(note_p, tag="goal_closure")
        atomic_write_text(note_p, ensure_clickable_dates_in_md(raw.rstrip() + "\n" + entry_md + "\n"))
    else:
        hdr = (
            "🧭 [[Цели на 55 лет]] -> [[План на 2027 год]] -> [[" + CLOSURE_NOTE_STEM + "]]\n\n"
            "# Журнал закрытия целей с обоснованием и калибровки причин\n\n"
            "## Записи закрытия и разбора отклонений\n"
            + entry_md + "\n"
        )
        note_p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(note_p, ensure_clickable_dates_in_md(hdr))

    same_cnt = sum(1 for v in cl["items"].values() if isinstance(v, dict) and v.get("reason_code") == rc)
    warn = ""
    if same_cnt >= 3:
        warn = (
            f"\n\n⚠️ КАЛИБРОВКА (паттерн 3+ раза): причина `#причина/{rc}` повторилась {same_cnt} раз(а). "
            "Рекомендация Ассистента: не переносите этот класс задач в прежнем виде - перестройте временной слот, условия или отмените лишнее."
        )
    return True, f"✅ Закрытие зафиксировано в [[{CLOSURE_NOTE_STEM}]] и EASE-реестре ({cid}): `#причина/{rc}`.{warn}"


def set_and_render_house_mode(cfg: Config, vindex: FullVaultIndex, mode_arg: str = "") -> tuple[bool, str]:
    st = load_director_state()
    arg = (mode_arg or "").strip().lower()
    if arg in HOUSE_MODES:
        st["house_mode"] = arg
        save_director_state(st)
    cur_mode = st.get("house_mode") or "мороз"
    if cur_mode not in HOUSE_MODES:
        cur_mode = "мороз"
    cfg_m = HOUSE_MODES[cur_mode]

    today = date.today()
    days_left = max(0, (HOUSE_DEADLINE - today).days)
    months_left = round(days_left / 30.4375, 1)
    pal = execute_pal_sandbox(
        json.dumps({"km_day": HOUSE_COMMUTE_SAVED_KM_PER_DAY, "work_days": 240, "rub_per_km": 6.5}),
        "km_year = km_day * work_days\nrub_year = round(km_year * rub_per_km)",
        json.dumps({"km_year": 9600, "rub_year": 62400}),
    )
    km_y = pal["actual"].get("km_year", 9600) if pal["ok"] else 9600
    rub_y = pal["actual"].get("rub_year", 62400) if pal["ok"] else 62400

    lines = [
        f"🔨 Умный Гант Дома (дедлайн переезда: 01.08.2029, осталось {months_left} мес. / {days_left} дн.)",
        f"– активный режим: {cfg_m['label']} (сменить: /house_mode мороз / зима / тепло)",
        f"– фокус режима: {cfg_m['focus']}",
        "– MVP Очереди 1 (без плиты): тепло + вода/душ/мойка посуды + 1 жилая комната + электрика + интернет",
        f"– эффект переезда (PAL-расчет, [ГИПОТЕЗА] 240 дн. x 6.5 р/км): -{km_y:,} км/год, экономия ~{rub_y:,} руб./год + плечо Таланкиных рядом".replace(",", " "),
        "– приоритетные шаги сейчас:",
    ]
    for i, t in enumerate(cfg_m["tasks"], 1):
        lines.append(f"  {i}. {t}")
    return True, "\n".join(lines)


def build_active_dialogue_brief(cfg: Config, vindex: FullVaultIndex, ref_day: Optional[date] = None) -> str:
    today = ref_day or date.today()
    today_str = today.strftime(cfg.date_format)
    st = load_director_state()
    control_items, paused_items = _read_control_and_paused_lists(cfg, vindex)
    rec = _collect_recent_uncompleted_and_reflections(cfg, vindex, days=14)

    days_house = max(0, (HOUSE_DEADLINE - today).days)
    months_house = round(days_house / 30.4375, 1)
    h_mode = st.get("house_mode") or "мороз"
    h_cfg = HOUSE_MODES.get(h_mode, HOUSE_MODES["мороз"])

    active_uncompleted: list[tuple[str, str]] = []
    weather_waiting: list[tuple[str, str]] = []
    past_timed_events: list[tuple[str, str]] = []
    for d_s, raw_t in rec['uncompleted_7d']:
        clean_t = clean_for_telegram(raw_t)
        if not clean_t:
            continue
        if _is_weather_deferred(clean_t, h_mode):
            weather_waiting.append((d_s, clean_t))
        elif d_s != today_str and TIMED_EVENT_RE.search(clean_t):
            past_timed_events.append((d_s, clean_t))
        else:
            active_uncompleted.append((d_s, clean_t))

    fin_line = f"неприкосновенная пенсия {round(PROTECTED_PENSION_RUB):,} руб./мес. (Почта РФ)".replace(",", " ")
    try:
        from bricks.finance_periods_and_debts import compute_obligations_summary
        ob = compute_obligations_summary(cfg, vindex)
        fin_line += (
            f" / обязательства: {round(ob['total_obligations_rub']):,} руб. "
            f"(физлица {round(ob['personal_debts_rub']):,} + ФССП {round(ob['fssp_obligations_rub']):,})"
        ).replace(",", " ")
    except Exception:
        pass

    top_ctrl = clean_for_telegram(control_items[0], max_len=105, strip_ctrl_prefix=True) if control_items else "список контроля чист"
    if active_uncompleted:
        top_unc = f"({active_uncompleted[0][0]}) {clean_for_telegram(active_uncompleted[0][1], max_len=95)}"
    elif past_timed_events:
        top_unc = f"({past_timed_events[0][0]}) {clean_for_telegram(past_timed_events[0][1], max_len=95)}"
    else:
        top_unc = "активных незакрытых задач за 7 дней нет"
    house_step_clean = clean_for_telegram(h_cfg["tasks"][0], max_len=130)

    q1 = "Какая ОДНА задача [ЯДРО] Архитектора сегодня идет в оплаченный R&D-слот на ПЗГО?"
    q2 = f"По задаче «{top_unc}» - делаем сегодня или закрываем через /close_goal <код> <причина>?"
    q3 = f"Режим Дома сейчас '{h_mode}' - берем шаг по Ганту или меняем (/house_mode мороз / зима / тепло)?"

    st["dialogue_session"] = {
        "last_brief_ts": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "active_focus": top_unc,
        "pending_questions": [q1, q2, q3],
        "turns": list((st.get("dialogue_session") or {}).get("turns") or [])[-10:],
    }
    save_director_state(st)

    lines = [
        f"🧭 Активный штаб Ассистента v4.3 ({today_str})",
        f"– режим бизнеса: {st.get('mode', 'ZERO_TO_ONE')} / дом до 01.08.2029: {months_house} мес. ({h_cfg['label']})",
        f"– тыл и финансы: {clean_for_telegram(fin_line)}",
        "",
        f"🟥 1. Напоминание о задачах на строгом контроле ({len(control_items)} шт.):",
    ]
    if control_items:
        for idx, c in enumerate(control_items[:6], 1):
            lines.append(f"  C{idx}. {clean_for_telegram(c, max_len=125, strip_ctrl_prefix=True)}")
    else:
        lines.append("  – активных задач на контроле нет")

    lines.append(f"\n⚠️ 2. Активные незакрытые задачи за 7 дн. ({len(active_uncompleted)}) и Отложенные ({len(paused_items)}):")
    if active_uncompleted:
        for d_s, txt in active_uncompleted[:5]:
            lines.append(f"  – ({d_s}) {clean_for_telegram(txt, max_len=115)}")
    else:
        lines.append("  – срочных незакрытых задач за 7 дней нет")
    if weather_waiting:
        lines.append(f"  – ❄️ ждут потепления (скрыто в режиме '{h_mode}'): {len(weather_waiting)} шт. (напр., {clean_for_telegram(weather_waiting[0][1], max_len=75)})")
    if past_timed_events:
        lines.append(f"  – 🕒 прошедшие события с ⏰ (закройте [x] или /close_goal): {len(past_timed_events)} шт. (напр., {past_timed_events[0][0]} - {clean_for_telegram(past_timed_events[0][1], max_len=70)})")

    lines.append("\n🧠 3. Рефлексия, утечки внимания и Калибровка причин:")
    if rec["avg_energy"] is not None:
        lines.append(f"  – среднее самочувствие (14 дн.): {rec['avg_energy']}/10")
    if rec["leaks_14d"]:
        ex_d, ex_t, _ = rec["leaks_14d"][0]
        lines.append(f"  – реальных утечек внимания (14 дн.): {len(rec['leaks_14d'])} (посл. {ex_d}: {clean_for_telegram(ex_t, max_len=85)}) -> контрмера: при энергии <5/10 отдых без экрана и сон в 22:00")
    else:
        lines.append("  – реальных утечек внимания (Instagram/скроллинг) за 14 дн. не зафиксировано")
    if rec["calibrated_patterns"]:
        pat_s = ", ".join(f"#причина/{k} ({v}x)" for k, v in rec["calibrated_patterns"])
        lines.append(f"  – ⚠️ сработала Калибровка (3+ раза): {pat_s}")

    lines.extend([
        "\n💡 4. Конкретные предложения решений на сегодня:",
        f"  1) Контроль C1: проверить статус «{top_ctrl}».",
        f"  2) Хвост 7 дней: закрыть «{top_unc}» либо зафиксировать причину через /close_goal.",
        f"  3) Дом ({h_mode}): {house_step_clean}.",
        "",
        "💬 5. Активный диалог (ответьте командой /reply <ваш ответ> или /director <ваш ответ>):",
        f"  – В1: {q1}",
        f"  – В2: {q2}",
        f"  – В3: {q3}",
    ])
    return "\n".join(lines)

def handle_director_dialogue_reply(cfg: Config, vindex: FullVaultIndex, user_reply: str) -> str:
    reply = (user_reply or "").strip()
    if not reply:
        return build_active_dialogue_brief(cfg, vindex)
    if detect_prompt_injection(reply):
        return "🛑 Ответ отклонен фильтром безопасности OWASP LLM01 (UNSUPPORTED_OR_INJECTION)."

    st = load_director_state()
    actions_taken: list[str] = []
    today = date.today()
    d_str = today.strftime(cfg.date_format)

    low = reply.lower()
    for mode_k in ("мороз", "зима", "тепло"):
        if re.search(rf"\b(?:режим\s+)?{mode_k}\b", low):
            if st.get("house_mode") != mode_k:
                st["house_mode"] = mode_k
                actions_taken.append(f"переключен режим Ганта Дома -> '{mode_k}'")
            break

    m_rc = REASON_TAG_RE.search(reply)
    if m_rc and m_rc.group(1).lower() in ALLOWED_REASON_CODES:
        ok_c, _ = record_goal_closure(cfg, vindex, m_rc.group(1).lower(), reply, day=today)
        if ok_c:
            st = load_director_state()
            actions_taken.append(f"записано закрытие цели (#причина/{m_rc.group(1).lower()})")

    cm = st.setdefault("commitments", {"display_order": "", "items": {}})
    cm_id = f"cm_{today.strftime('%Y%m%d')}_{hashlib.sha1(reply.encode('utf-8')).hexdigest()[:6]}"
    cm["items"][cm_id] = {
        "owner_role_id": "owner",
        "action": reply[:240],
        "deadline": today.isoformat(),
        "status": "OPEN",
    }
    c_ord = [x for x in (cm.get("display_order") or "").split(",") if x]
    if cm_id not in c_ord:
        c_ord.append(cm_id)
        cm["display_order"] = ",".join(c_ord[-40:])

    ds = st.setdefault("dialogue_session", {"last_brief_ts": "", "active_focus": "", "pending_questions": [], "turns": []})
    turns = list(ds.get("turns") or [])
    turns.append({"ts": datetime.now().strftime("%Y-%m-%d %H:%M"), "operator": reply[:300]})
    ds["turns"] = turns[-15:]
    save_director_state(st)

    agent_hint = "Агент-Стратег и Аналитик"
    if any(k in low for k in ("код", "бот", "obsidian", "api", "ассистент", "ядро", "архитектор", "ганта")):
        agent_hint = "Агент-Инженер / Продукт"
    elif any(k in low for k in ("клиент", "пилот", "продаж", "оффер", "маркетинг", "продвиж")):
        agent_hint = "Агент-Маркетинг и Распространение"
    elif any(k in low for k in ("суд", "фссп", "иск", "жалоб", "прожиточ", "юрид", "субсид")):
        agent_hint = "Агент-Юрист"
    elif any(k in low for k in ("долг", "деньг", "бюджет", "пенси", "резерв", "расход", "смет")):
        agent_hint = "Агент-Финансист"

    h_mode = st.get("house_mode") or "мороз"
    h_task = HOUSE_MODES.get(h_mode, HOUSE_MODES["мороз"])["tasks"][0]

    out = [
        f"✅ Принято в Активный штаб ({d_str}) и зафиксировано как обязательство [{cm_id}]:",
        f"– ваш вектор: {reply[:220]}",
        f"– назначенный контур «Архитектора»: {agent_hint}",
    ]
    if actions_taken:
        out.append("– выполненные автодействия: " + "; ".join(actions_taken))
    out.extend([
        f"– привязка к Дому (режим '{h_mode}'): {h_task}",
        "– следующий шаг: если по итогам дня потребуется независимая проверка плана/цифр, запустите /audit_b <название заметки>, а вечером за рулем - /road вечер.",
    ])
    return "\n".join(out)


def build_road_meeting_brief(cfg: Config, vindex: FullVaultIndex, slot: str = "auto") -> str:
    now = datetime.now()
    eff_slot = slot.strip().lower()
    if eff_slot not in ("утро", "вечер", "morning", "evening"):
        eff_slot = "вечер" if now.hour >= 14 else "утро"
    is_evening = eff_slot in ("вечер", "evening")

    control_items, _ = _read_control_and_paused_lists(cfg, vindex)
    st = load_director_state()
    h_mode = st.get("house_mode") or "мороз"
    h_task = HOUSE_MODES.get(h_mode, HOUSE_MODES["мороз"])["tasks"][0]

    if not is_evening:
        lines = [
            f"🚗 УТРЕННЕЕ ДОРОЖНОЕ СОВЕЩАНИЕ ({now.strftime('%d.%m.%Y')})",
            "Ответьте через /reply <надиктовка> - Ассистент зафиксирует обязательство и назначит ИИ-агента:",
            "1. Главный фокус на R&D-слот на ПЗГО (1 шаг по [ЯДРО] Архитектора).",
            f"2. Ревизия контроля ({len(control_items)} дел): действие по C1 ({clean_for_telegram(control_items[0], max_len=85, strip_ctrl_prefix=True) if control_items else 'пусто'})?",
            f"3. План по Дому (режим '{h_mode}'): берем '{clean_for_telegram(h_task, max_len=85)}' или меняем режим?",
        ]
    else:
        lines = [
            f"🚗 ВЕЧЕРНЕЕ ДОРОЖНОЕ СОВЕЩАНИЕ ({now.strftime('%d.%m.%Y')})",
            "Закрываем день за рулем, чтобы освободить вечер дома! Надиктуйте 4 пункта:",
            "1. Факты, победы дня и финансовые операции (разнесение по хранилищам).",
            "2. Что осталось невыполненным и ПОЧЕМУ (/close_goal <код> <разбор> или #причина/...).",
            "3. Самочувствие (1-10) и защита вечера от Instagram (при усталости - отдых без экрана и сон до 22:30).",
            "4. Главный 1 шаг на завтрашнее утро.",
        ]
    return "\n".join(lines)


def build_architect_orchestration_status() -> str:
    st = load_director_state()
    rg = st.get("runtime_guard") or {}
    au = st.get("audit") or {}
    m = au.get("metrics") or {}

    def _f(v: Optional[float]) -> str:
        return "N/A" if v is None else f"{v:.2f}"

    lines = [
        "🏛️ Оркестратор «Архитектор» v4.1 + Алгоритм критической проверки v4.0",
        f"– режим: {st.get('mode', 'ZERO_TO_ONE')} (Innovation Accounting L1/L2/L3, фильтры Failure Demand и AI Velocity Illusion)",
        f"– runtime_guard: итераций={rg.get('iteration_count', 0)}, лимит откатов на модуль={rg.get('max_rollbacks_per_module', 2)}, история откатов={len(rg.get('rollback_history') or [])}",
        f"– последний аудит ({au.get('contour_used', 'CONTOUR_B_ISOLATED')}): {au.get('last_verdict', 'NOT_RUN')} / Precision={_f(m.get('precision'))}, Attr_p={_f(m.get('attr_p'))}, Degradation={_f(m.get('degradation'))}, Preservation={_f(m.get('preservation'))}, F1-AP={_f(m.get('f1_ap'))}",
        f"– обязательств в работе (DIHA): {len((st.get('commitments') or {}).get('items') or {})} / закрытий целей: {len((st.get('closures') or {}).get('items') or {})}",
        "",
        "🤖 5 подчиненных ИИ-агентов (распределение задач):",
    ]
    for aid, info in ARCHITECT_SUBAGENTS.items():
        mods = ", ".join(info["v4_modules"])
        lines.append(f"  – {info['name']} [{mods}]: {info['mission']}")
    return "\n".join(lines)