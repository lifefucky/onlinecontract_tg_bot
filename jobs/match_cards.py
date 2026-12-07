"""Telegram presentation of a procurement card and its price-list matches."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from html import escape
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from matching.search import ASSESSMENT_FIELDS, SKU_CONFLICT, SKU_MATCH, SKU_REVIEW

BUCKET_FIT = "fit"
BUCKET_BORDERLINE = "borderline"
BUCKET_TITLE = {BUCKET_FIT: "Подходит", BUCKET_BORDERLINE: "Пограничный"}
DETAIL_PAGE_SIZE = 3
CARD_TOKEN_LENGTH = 16
_MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября",
           "октября", "ноября", "декабря")


def matched_lines(record: dict) -> list[dict]:
    return [line for line in record.get("lines") or [] if line.get("relation") == "in_scope"]


def content_hash(record: dict) -> str:
    """Version the summary and the exact positions behind its button."""
    payload = {
        "card": format_match_card(record),
        "bucket": record.get("bucket"),
        "lines": [
            {
                "category": line.get("category"),
                "name": line.get("tender_name"),
                "qty": line.get("qty"),
                "similar": line.get("similar"),
                "unit": line.get("unit"),
                **{field: line[field] for field in ASSESSMENT_FIELDS if field in line},
            }
            for line in matched_lines(record)
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _clip(value: object, limit: int) -> str:
    if value is None:
        return ""
    text = " ".join(str(value).split())
    if len(text) <= limit:
        return text
    prefix = text[:limit - 1]
    natural = prefix.rsplit(" ", 1)[0]
    return (natural if len(natural) >= limit // 2 else prefix).rstrip() + "…"


def _title(record: dict) -> str:
    procedure_id = int(record["procedure_id"])
    name = _clip(record.get("name"), 170) or "Конкурсный лист"
    link = record.get("link")
    try:
        parts = urlsplit(link) if isinstance(link, str) and len(link) <= 400 else None
    except ValueError:
        parts = None
    if parts is None or parts.scheme not in {"http", "https"} or not parts.netloc:
        link = f"https://onlinecontract.ru/tenders/{procedure_id}"
    return f'<b><a href="{escape(link, quote=True)}">{escape(name)} · №{procedure_id}</a></b>'


def _field(label: str, value: str) -> str:
    return f"<b>{label}</b> — {escape(value)}"


def _deadline(value: object) -> str:
    raw = _clip(value, 80)
    if not raw or len(raw) <= 10:
        return raw
    try:
        deadline = datetime.strptime(raw, "%d.%m.%Y %H:%M")
    except ValueError:
        try:
            deadline = datetime.fromisoformat(raw)
        except ValueError:
            return raw
    suffix = ""
    if deadline.tzinfo is not None:
        deadline = deadline.astimezone(ZoneInfo("Europe/Moscow"))
        suffix = " МСК"
    return f"{deadline.day} {_MONTHS[deadline.month - 1]} {deadline.year}, {deadline:%H:%M}{suffix}"


def format_match_card(record: dict) -> str:
    """Compact, public-facing card. Keep terms and the headline in separate blocks."""
    metadata = []
    terms = []
    window = record.get("trade_window") or {}
    for label, value in (("Заказчик", _clip(record.get("owner"), 125)),
                         ("Приём предложений до", _deadline(window.get("end")))):
        if value:
            metadata.append(_field(label, value))
    vat = _clip(record.get("nds"), 16)
    if record.get("useNDS") and vat:
        metadata.append(_field("НДС", f"{vat} %"))
    elif record.get("useNDS") == 0:
        metadata.append(_field("НДС", "Нет"))
    for label, key in (("Оплата", "ownerSrok"), ("Поставка", "ownerSklad")):
        if value := _clip(record.get(key), 240):
            terms.append(_field(label, value))
    return "\n\n".join(block for block in (_title(record), "\n".join(metadata), "\n".join(terms)) if block)


def _detail_block(line: dict) -> str:
    name = _clip(line.get("tender_name"), 150) or "Позиция"
    block = [f"<b>{escape(name)}</b>"]
    candidates = line.get("similar") or []
    if candidates and (candidate := _clip(candidates[0], 150)):
        block.append(_field("В прайсе", candidate))
    if category := _clip(line.get("category"), 55):
        block.append(_field("Категория", category))
    differences = _clip(", ".join(line.get("sku_differences") or []), 85)
    missing = _clip(", ".join(line.get("sku_missing") or []), 85)
    if differences or line.get("sku_match") == SKU_CONFLICT:
        block.append(_field("Расходится", differences or "характеристики товара"))
    if missing or line.get("sku_match") == SKU_REVIEW:
        block.append(_field("Уточнить", missing or "характеристики товара"))
    if line.get("sku_match") == SKU_MATCH and not differences and not missing:
        block.append("Совпадает по описанию")
    return "\n".join(block)


def format_match_details(record: dict, page: int) -> tuple[str, int]:
    """Render three positions at a time with a blank line between positions."""
    lines = matched_lines(record)
    total = max(1, (len(lines) + DETAIL_PAGE_SIZE - 1) // DETAIL_PAGE_SIZE)
    if not 1 <= page <= total:
        raise ValueError("Invalid details page")
    start = (page - 1) * DETAIL_PAGE_SIZE
    heading = "Совпадения с прайсом" + (f" · {page}/{total}" if total > 1 else "")
    blocks = [_title(record), f"<b>{heading}</b>"]
    blocks.extend(_detail_block(line) for line in lines[start:start + DETAIL_PAGE_SIZE])
    if not lines:
        blocks.append("Совпадений для просмотра нет.")
    return "\n\n".join(blocks), total


def match_card_keyboard(
    procedure_id: int, content_hash: str, *, page: int = 0, pages: int = 1, for_admin: bool = False,
) -> InlineKeyboardMarkup:
    token = content_hash[:CARD_TOKEN_LENGTH]

    def tab(text: str, target: int) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=text, callback_data=f"mv|{procedure_id}|{token}|{target}")

    if not page:
        return InlineKeyboardMarkup(inline_keyboard=[[tab("Совпадения с прайсом", 1)]])
    rows = []
    pagination = []
    if page > 1:
        pagination.append(tab("‹ Предыдущие", page - 1))
    if page < pages:
        pagination.append(tab("Следующие ›", page + 1))
    if pagination:
        rows.append(pagination)
    if for_admin:
        rows.append([
            InlineKeyboardButton(text="Подходит", callback_data=f"mf|{procedure_id}|1|{token}"),
            InlineKeyboardButton(text="Не подходит", callback_data=f"mf|{procedure_id}|0|{token}"),
        ])
    rows.append([tab("← К конкурсному листу", 0)])
    return InlineKeyboardMarkup(inline_keyboard=rows)
