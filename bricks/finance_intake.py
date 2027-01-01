from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import re
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs

from bricks.finance_ssot_v3 import (
    ClassificationRule,
    Direction,
    FlowType,
    IngestResult,
    MarkdownFinanceSSOT,
    OperatorFinanceProfile,
    fmt_minor,
    to_minor,
)
from lego_core import Config, log

P = chr(124)

FNS_QR_LINE_RE = re.compile(
    r"t=(\d{8})T(\d{4,6})&s=([0-9]+(?:[.,][0-9]{1,2})?)&fn=(\d+)&i=(\d+)&fp=(\d+)(?:&n=(\d+))?",
    flags=re.IGNORECASE,
)


def parse_fns_qr_string(raw_qr: str) -> Optional[dict[str, Any]]:
    s = (raw_qr or "").strip()
    m = FNS_QR_LINE_RE.search(s)
    if not m:
        qs = parse_qs(s, keep_blank_values=False)
        if not all(k in qs for k in ("t", "s", "fn", "i", "fp")):
            return None
        d_raw, amt_s = qs["t"][0][:8], qs["s"][0]
        fn_v, fd_v, fp_v = qs["fn"][0], qs["i"][0], qs["fp"][0]
        n_v = qs.get("n", ["1"])[0]
    else:
        d_raw, _, amt_s, fn_v, fd_v, fp_v, n_v = m.groups()
        n_v = n_v or "1"

    try:
        dt_v = datetime.strptime(d_raw, "%Y%m%d").date()
        amt_minor = to_minor(amt_s)
    except Exception:
        return None
    if amt_minor <= 0:
        return None

    is_refund = str(n_v).strip() == "2"
    return {
        "cash_date": dt_v,
        "amount_minor": amt_minor,
        "amount_str": f"{amt_minor / 100:.2f}",
        "direction": "in" if is_refund else "out",
        "explicit_flow": "refund" if is_refund else None,
        "fiscal_key": f"{fn_v}:{fd_v}:{fp_v}",
        "fn": fn_v, "fd": fd_v, "fp": fp_v,
        "raw_qr": s[:200],
    }


def decode_qr_from_image_local(image_path: Path) -> Optional[str]:
    if not image_path.exists():
        return None
    try:
        import cv2  # type: ignore
        img = cv2.imread(str(image_path))
        if img is not None:
            det = cv2.QRCodeDetector()
            val, _, _ = det.detectAndDecode(img)
            if val and ("fn=" in val.lower() or "s=" in val.lower()):
                return val.strip()
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            val2, _, _ = det.detectAndDecode(gray)
            if val2 and ("fn=" in val2.lower() or "s=" in val2.lower()):
                return val2.strip()
    except Exception:
        pass
    try:
        from PIL import Image  # type: ignore
        from pyzbar.pyzbar import decode as zbar_decode  # type: ignore
        with Image.open(str(image_path)) as im:
            for obj in zbar_decode(im):
                txt = obj.data.decode("utf-8", errors="ignore").strip()
                if txt and ("fn=" in txt.lower() or "s=" in txt.lower()):
                    return txt
    except Exception:
        pass
    return None


def _compress_image_to_jpeg_b64(image_path: Path, max_side: int = 1024) -> tuple[str, str]:
    try:
        from PIL import Image  # type: ignore
        with Image.open(str(image_path)) as im:
            im = im.convert("RGB")
            im.thumbnail((max_side, max_side))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=82, optimize=True)
            return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"
    except Exception:
        raw = image_path.read_bytes()
        mime = "image/png" if image_path.suffix.lower() == ".png" else "image/jpeg"
        return base64.b64encode(raw).decode("ascii"), mime


def extract_receipt_via_vision_fallback(cfg: Config, image_path: Path, caption: str = "") -> Optional[dict[str, Any]]:
    api_key = (
        getattr(cfg, "gemini_api_key", None)
        or getattr(cfg, "google_api_key", None)
        or os.environ.get("GEMINI_API_KEY")
        or os.environ.get("GOOGLE_API_KEY")
    )
    if not api_key:
        return None
    model = getattr(cfg, "gemini_model", None) or "gemini-2.5-flash"
    b64_img, mime = _compress_image_to_jpeg_b64(image_path, max_side=1024)
    prompt = (
        "Извлеки данные кассового чека или банковского скриншота строго в JSON без пояснений: "
        '{"date":"YYYY-MM-DD","amount":1234.50,"currency":"руб.","direction":"out","merchant":"название",'
        '"description":"кратко что куплено","fn":"","fd":"","fp":"","items":[]}. '
        "Если есть позиции разных категорий, укажи items:[{\"name\":\"...\",\"amount\":100.0}]. "
        f"Подпись оператора: {caption or 'нет'}."
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}, {"inline_data": {"mime_type": mime, "data": b64_img}}]}],
        "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={str(api_key).strip()}"
    try:
        req = urllib.request.Request(
            url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="ignore"))
        txt = body["candidates"][0]["content"]["parts"][0]["text"]
        m_json = re.search(r"\{[\s\S]*\}", txt)
        if not m_json:
            return None
        parsed = json.loads(m_json.group(0))
        return parsed if (isinstance(parsed, dict) and parsed.get("amount")) else None
    except Exception as exc:
        log.warning("[FIN_INTAKE] Ошибка Vision-резерва чека: %s", exc)
        return None


def _format_single_ingest_reply(res: IngestResult, currency: str, mode_note: str) -> str:
    if res.action == "duplicate_skipped" and res.tx:
        return (
            f"ℹ️ Чек/операция уже есть в учете ({res.reason}):\n"
            f"• {res.tx.cash_date}: {'+' if res.tx.direction == 'in' else '-'}{fmt_minor(res.tx.amount_minor, currency)} ({res.tx.category})"
        )
    if res.action == "auto_reconciled" and res.tx and res.replaced_tx:
        return (
            f"✅ Чек сверен автоматически ({mode_note})!\n"
            f"• Заменена оценка: ~{fmt_minor(res.replaced_tx.amount_minor, currency)} ({res.replaced_tx.cash_date})\n"
            f"• Итоговая сумма: {'+' if res.tx.direction == 'in' else '-'}{fmt_minor(res.tx.amount_minor, currency)} ({res.tx.category})\n"
            f"• Старая оценка перенесена в «Архив сверенных оценок»."
        )
    if res.action == "queued_hitl" and res.hitl_item and res.tx:
        return (
            f"⚠️ Требуется подтверждение сверки (HITL, {mode_note}):\n"
            f"• Новый документ: {res.tx.cash_date} {'+' if res.tx.direction == 'in' else '-'}{fmt_minor(res.tx.amount_minor, currency)} ({res.tx.category})\n"
            f"• Похожая запись: {res.hitl_item.candidate_summary}\n"
            f"• Отклонение: {res.hitl_item.reason} (совпадение {int(res.hitl_item.score * 100)}%)\n\n"
            "Нажмите «⚖️ Сверка (HITL)» в меню Финансы для выбора действия."
        )
    if res.tx:
        return (
            f"✅ Операция записана в первичный массив ({mode_note}):\n"
            f"• {res.tx.cash_date}: {'+' if res.tx.direction == 'in' else '-'}{fmt_minor(res.tx.amount_minor, currency)} ({res.tx.category}: {res.tx.description})"
        )
    return "⚠️ Не удалось обработать документ."


def ingest_fns_qr_text(
    ssot: MarkdownFinanceSSOT,
    qr_text: str,
    caption: str = "",
    ref_today: Optional[date] = None,
) -> tuple[IngestResult, str]:
    parsed = parse_fns_qr_string(qr_text)
    if not parsed:
        return IngestResult("duplicate_skipped", reason="invalid_qr"), "⚠️ Строка не похожа на QR-код чека ФНС."
    desc = (caption or "").strip() or f"Чек ФНС (ФД {parsed['fd']})"
    res = ssot.ingest_to_monthly_ledger(
        cash_date=parsed["cash_date"], direction=parsed["direction"], amount=parsed["amount_str"],
        description=desc, source_id=f"fns_qr:{parsed['fiscal_key']}", evidence_level="fiscal_receipt",
        fiscal_key=parsed["fiscal_key"], merchant=caption.strip()[:50],
        explicit_flow=parsed["explicit_flow"], ref_today=ref_today,
    )
    return res, _format_single_ingest_reply(res, ssot.profile.base_currency, "QR ФНС, 0 токенов")


def process_receipt_image(
    cfg: Config,
    ssot: MarkdownFinanceSSOT,
    image_path: Path,
    caption: str = "",
    allow_vision: bool = True,
    ref_today: Optional[date] = None,
) -> tuple[Optional[IngestResult], str]:
    qr_raw = decode_qr_from_image_local(image_path)
    if qr_raw:
        return ingest_fns_qr_text(ssot, qr_raw, caption=caption, ref_today=ref_today)
    if not allow_vision:
        return None, "⚠️ QR-код на фото не распознан локально (Vision-резерв отключен)."

    vis = extract_receipt_via_vision_fallback(cfg, image_path, caption=caption)
    if not vis:
        return None, "⚠️ Не удалось распознать ни QR-код, ни текст чека на фото. Попробуйте сфотографировать QR четче или пришлите сумму текстом."

    try:
        dt_v = datetime.strptime(str(vis.get("date") or "")[:10], "%Y-%m-%d").date()
    except Exception:
        dt_v = ref_today or date.today()

    direction: Direction = "in" if str(vis.get("direction") or "out").lower() == "in" else "out"
    merchant = str(vis.get("merchant") or caption or "").strip()
    desc = str(vis.get("description") or merchant or "Чек (Vision)").strip()
    fn_v, fd_v, fp_v = str(vis.get("fn") or ""), str(vis.get("fd") or ""), str(vis.get("fp") or "")
    f_key = f"{fn_v}:{fd_v}:{fp_v}" if (fn_v and fd_v and fp_v) else None
    file_hash = hashlib.sha1(image_path.read_bytes()).hexdigest()[:12]

    items = vis.get("items") if isinstance(vis.get("items"), list) else []
    valid_items = [it for it in items if isinstance(it, dict) and it.get("name") and float(it.get("amount") or 0) > 0]
    if len(valid_items) >= 2:
        by_cat: dict[str, tuple[int, list[str]]] = {}
        for it in valid_items:
            amt_m = to_minor(it["amount"])
            _, cat_i, _, _ = ssot.classify(direction, amt_m, str(it["name"]), merchant=merchant)
            prev_m, prev_names = by_cat.get(cat_i, (0, []))
            prev_names.append(str(it["name"])[:30])
            by_cat[cat_i] = (prev_m + amt_m, prev_names)
        if len(by_cat) >= 2:
            grp_id = f_key or f"vis_{file_hash}"
            replies: list[str] = [f"✅ Сплит-чек разнесен на {len(by_cat)} категории (Vision):"]
            last_res: Optional[IngestResult] = None
            for idx_c, (cat_k, (cat_m, names_l)) in enumerate(by_cat.items(), 1):
                r_part = ssot.ingest_to_monthly_ledger(
                    cash_date=dt_v, direction=direction, amount=f"{cat_m / 100:.2f}",
                    description=f"{merchant}: {', '.join(names_l[:4])}".strip(": "),
                    source_id=f"vis:{file_hash}#{idx_c}", evidence_level="fiscal_receipt",
                    fiscal_key=f"{f_key}#{idx_c}" if f_key else None, split_group=grp_id,
                    merchant=merchant, explicit_category=cat_k, ref_today=ref_today,
                )
                last_res = r_part
                replies.append(f"  – {cat_k}: {fmt_minor(cat_m, ssot.profile.base_currency)} [{r_part.action}]")
            return last_res, "\n".join(replies)

    res = ssot.ingest_to_monthly_ledger(
        cash_date=dt_v, direction=direction, amount=vis["amount"], description=desc,
        source_id=f"vis:{file_hash}", evidence_level="fiscal_receipt",
        orig_currency=str(vis.get("currency") or ssot.profile.base_currency),
        fiscal_key=f_key, merchant=merchant, ref_today=ref_today,
    )
    return res, _format_single_ingest_reply(res, ssot.profile.base_currency, "Vision OCR")


DATE_HEADER_KW = ("дата операции", "дата платежа", "дата транзакции", "дата", "date")
AMT_HEADER_KW = ("сумма операции", "сумма платежа", "сумма списания", "сумма в валюте счета", "сумма", "amount")
DESC_HEADER_KW = ("описание", "назначение платежа", "назначение", "контрагент", "мерчант", "детали", "description", "merchant")
CAT_HEADER_KW = ("категория", "category")
STATUS_HEADER_KW = ("статус", "status")
SIGN_TYPE_HEADER_KW = ("тип операции", "тип", "направление", "direction")


def _decode_csv_bytes(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "cp1251", "utf-8", "windows-1251"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="ignore")


def _parse_bank_date(s: str) -> Optional[date]:
    txt = (s or "").strip().split()[0].strip('"')
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y", "%d.%m.%y"):
        try:
            return datetime.strptime(txt, fmt).date()
        except ValueError:
            continue
    return None


def _parse_bank_signed_amount(s: str) -> tuple[Optional[Direction], int]:
    raw = (s or "").replace("\u00a0", " ").replace(" ", "").replace(",", ".").strip()
    raw = re.sub(r"(?:" + P.join([r"руб\.?", r"р\.?", "₽", "RUB", "USD", "EUR"]) + r")$", "", raw, flags=re.IGNORECASE).strip()
    if not raw:
        return None, 0
    explicit_dir: Optional[Direction] = None
    if raw.startswith("-"):
        explicit_dir, raw = "out", raw[1:]
    elif raw.startswith("+"):
        explicit_dir, raw = "in", raw[1:]
    try:
        minor = to_minor(raw)
    except Exception:
        return None, 0
    return (explicit_dir, minor) if minor > 0 else (None, 0)


def _find_col_index(headers_low: list[str], keywords: tuple[str, ...]) -> int:
    for kw in keywords:
        for i, h in enumerate(headers_low):
            if h == kw or kw in h:
                return i
    return -1


def process_bank_csv_file(
    ssot: MarkdownFinanceSSOT,
    csv_path: Path,
    ref_today: Optional[date] = None,
) -> tuple[dict[str, Any], str]:
    if not csv_path.exists():
        return {"error": "file_not_found"}, "⚠️ Файл выписки не найден."
    text = _decode_csv_bytes(csv_path.read_bytes())
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        return {"error": "empty_csv"}, "⚠️ Файл выписки пуст или содержит меньше 2 строк."

    sample = "\n".join(lines[:5])
    delim = ";" if sample.count(";") >= sample.count(",") else ("," if sample.count(",") >= sample.count("\t") else "\t")
    rows = list(csv.reader(io.StringIO(text), delimiter=delim))

    hdr_idx = -1
    idx_date = idx_amt = idx_desc = idx_cat = idx_status = idx_type = -1
    for i, r in enumerate(rows[:10]):
        h_low = [c.strip().lower().strip('"') for c in r]
        d_i, a_i = _find_col_index(h_low, DATE_HEADER_KW), _find_col_index(h_low, AMT_HEADER_KW)
        if d_i != -1 and a_i != -1:
            hdr_idx, idx_date, idx_amt = i, d_i, a_i
            idx_desc = _find_col_index(h_low, DESC_HEADER_KW)
            idx_cat = _find_col_index(h_low, CAT_HEADER_KW)
            idx_status = _find_col_index(h_low, STATUS_HEADER_KW)
            idx_type = _find_col_index(h_low, SIGN_TYPE_HEADER_KW)
            break

    if hdr_idx == -1:
        return {"error": "headers_not_found"}, "⚠️ Не найдены колонки «Дата» и «Сумма» в CSV-выписке."

    stats = {"inserted": 0, "auto_reconciled": 0, "duplicate_skipped": 0, "queued_hitl": 0, "skipped_rows": 0}
    reconciled_notes: list[str] = []

    for r_num, r in enumerate(rows[hdr_idx + 1 :], start=hdr_idx + 2):
        if len(r) <= max(idx_date, idx_amt):
            stats["skipped_rows"] += 1
            continue
        if idx_status != -1 and idx_status < len(r):
            if any(bad in r[idx_status].strip().lower() for bad in ("failed", "отклон", "отмен", "ошибк")):
                stats["skipped_rows"] += 1
                continue

        dt_v = _parse_bank_date(r[idx_date])
        dir_v, amt_m = _parse_bank_signed_amount(r[idx_amt])
        if not dt_v or amt_m <= 0:
            stats["skipped_rows"] += 1
            continue

        desc_s = r[idx_desc].strip() if (idx_desc != -1 and idx_desc < len(r)) else ""
        cat_bank = r[idx_cat].strip() if (idx_cat != -1 and idx_cat < len(r)) else ""
        type_s = r[idx_type].strip().lower() if (idx_type != -1 and idx_type < len(r)) else ""

        if dir_v is None:
            dir_v = "in" if any(k in type_s for k in ("поступ", "зачисл", "приход", "credit", "income")) else "out"

        full_desc = desc_s or cat_bank or "Банковская операция"
        src_hash = hashlib.sha1(f"{dt_v.isoformat()};{dir_v};{amt_m};{full_desc.lower()};{r_num}".encode("utf-8")).hexdigest()[:12]
        res = ssot.ingest_to_monthly_ledger(
            cash_date=dt_v, direction=dir_v, amount=f"{amt_m / 100:.2f}", description=full_desc,
            source_id=f"bank_csv:{src_hash}", evidence_level="bank_export", merchant=desc_s[:50], ref_today=ref_today,
        )
        stats[res.action] = stats.get(res.action, 0) + 1
        if res.action == "auto_reconciled" and res.tx and res.replaced_tx:
            reconciled_notes.append(
                f"  – {res.tx.cash_date}: ~{fmt_minor(res.replaced_tx.amount_minor, ssot.profile.base_currency)} -> {fmt_minor(res.tx.amount_minor, ssot.profile.base_currency)} ({res.tx.category})"
            )

    summary = [
        f"📄 Импорт CSV-выписки «{csv_path.name}» завершен (0 токенов):",
        f"• Добавлено новых операций: {stats['inserted']}",
        f"• Автосверено (заменены примерные оценки ~): {stats['auto_reconciled']}",
        f"• Пропущено дублей: {stats['duplicate_skipped']}",
    ]
    if stats["queued_hitl"] > 0:
        summary.append(f"• ⚠️ Отправлено на ваше подтверждение (HITL): {stats['queued_hitl']} - нажмите «⚖️ Сверка (HITL)»")
    if reconciled_notes:
        summary.append("")
        summary.append("Автоматически скорректированы оценки:")
        summary.extend(reconciled_notes[:8])
    return stats, "\n".join(summary)


def render_next_hitl_card(ssot: MarkdownFinanceSSOT) -> tuple[str, Optional[str]]:
    q = ssot.load_hitl_queue()
    if not q:
        return "✅ Очередь спорных сверок (HITL) пуста - все чеки и выписки сверены.", None
    item = q[0]
    inc = item["incoming_tx"]
    cur = ssot.profile.base_currency
    sgn = "+" if inc.get("direction") == "in" else "-"
    txt = "\n".join([
        f"⚖️ Спорная сверка (1 из {len(q)}) [ID: {item['hitl_id']}]", "",
        f"• Новый документ ({inc.get('evidence_level')}): {inc.get('cash_date')} {sgn}{fmt_minor(int(inc.get('amount_minor', 0)), cur)}",
        f"  Категория: {inc.get('category')} / {inc.get('description')}",
        f"• Похожая запись в массиве: {item.get('candidate_summary')}",
        f"• Причина вопроса: {item.get('reason')} (сходство {int(float(item.get('score', 0)) * 100)}%)", "",
        "Выберите действие кнопкой ниже:",
    ])
    return txt, str(item["hitl_id"])


def learn_operator_rule(
    profile_path: Path,
    direction: Direction,
    category: str,
    keyword: str,
    flow_type: Optional[FlowType] = None,
) -> str:
    kw, cat = (keyword or "").strip().lower(), (category or "").strip()
    if not kw or not cat:
        return "⚠️ Укажите категорию и ключевое слово (пример: /menu add_rule расход Продукты вкусвилл)."
    prof = OperatorFinanceProfile.from_json_file(profile_path) if profile_path.exists() else OperatorFinanceProfile(operator_id="operator")
    eff_flow: FlowType = flow_type or ("income_active" if direction == "in" else "expense")
    rid = f"user_{hashlib.sha1(f'{direction}:{cat}:{kw}'.encode('utf-8')).hexdigest()[:8]}"
    prof.rules = [r for r in prof.rules if r.rule_id != rid]
    prof.rules.append(ClassificationRule(rule_id=rid, direction=direction, flow_type=eff_flow, category=cat, keywords=[kw], priority=96))
    prof.to_json_file(profile_path)
    return f"✅ Правило сохранено в профиль: «{kw}» -> {cat} ({eff_flow}). Все новые чеки и выписки будут разноситься автоматически."
