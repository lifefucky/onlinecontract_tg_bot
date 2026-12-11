"""Description evidence for product matching before any LLM call."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

from matching.lexical import parse_product
from matching.products import product_text, product_type, same_type

_ARTICLE = re.compile(r"\b(?:артикул|арт|код(?:\s+товара)?|ean|gtin|sku|mpn)\b[\s.:№#-]*[\w/.-]+")
_LABELLED_ATTRIBUTE = re.compile(r"\b(?:размер|цвет|материал|фасовка|аромат|страна|производитель|бренд)"
                                 r"\s*[:=]\s*[\w/.-]+")
_JOINED_QUANTITY = re.compile(r"(?<=[а-я])-(?=\d+(?:\.\d+)?\s*(?:мл|л|кг|г|гр|шт|мкм|мм|см)\b)")
_NUMBER_OR_CODE = re.compile(r"\b[\w./-]*\d[\w./-]*\b")
_WORDS = re.compile(r"[a-zа-я]+")
_SIZE_AND_PACKAGING = frozenset("в л мл ml кг kg г гр шт уп упак кор мкм мкр мм см м лист листов листа пар "
                                "xs s m l xl xxl xxxl пвд пнд пвх пэт".split())
_COUNTRIES = frozenset({"россия", "рф", "китай", "турция"})
_ATTRIBUTE = re.compile(
    r"(?:размер|цвет|фасовк|упаковк|аромат|масса|объем|толщин|плотност|"
    r"черн(?!ил)|бел(?!изн)|красн|син(?:ий|яя|ее|ие|его|ей|юю|их|им)|"
    r"зелен|голуб|желт|прозрачн|серебрист|фиолетов|оранжев|розов|сер(?:ый|ая|ое|ые)|"
    r"нитрилов|латексн|винилов|резинов|пластиков|пластмасс|металлическ|"
    r"деревянн|оцинкован|стерильн|нестерильн|концев|поперечн|продольн)"
)
_GENERIC = frozenset(
    "деталь изделие комплект материал набор оборудование пластина позиция продукция товар часть "
    "тип модель характеристика страна жидкость средство порошок крышка нож щетка щётка диспенсер "
    "емкость ёмкость стакан пакет мешок пленка плёнка".split()
)
_PURPOSE = re.compile(r"\b(?:для|от|против)\s+(.+)")


@dataclass(frozen=True)
class ProductDescription:
    text: str
    kind: str | None
    head: str | None
    context: frozenset[str]
    unchanged: bool


@lru_cache(maxsize=32_768)
def describe_product(name: str) -> ProductDescription:
    normalized = product_text(name)
    without_code = _ARTICLE.sub(" ", normalized)
    without_code = _LABELLED_ATTRIBUTE.sub(" ", without_code)
    without_code = _NUMBER_OR_CODE.sub(" ", _JOINED_QUANTITY.sub(" ", without_code))
    words = _WORDS.findall(re.sub(r"\bд/\s*", "для ", without_code))
    words = [word for word in words if word not in _SIZE_AND_PACKAGING and word not in _COUNTRIES
             and not _ATTRIBUTE.match(word)]
    text = " ".join(words)
    parsed = parse_product(text)
    head = parsed.head if parsed.head and len(parsed.head) >= 3 else None
    kind = product_type(text)
    purpose = _PURPOSE.search(text)
    context = parsed.lemmas - {head} - _GENERIC
    if purpose:
        # Equipment or application names can be written in Latin script.
        context |= frozenset(word for word in _WORDS.findall(purpose[1]) if word.isascii() and len(word) >= 3)
    unchanged = words == _WORDS.findall(normalized) and not re.search(r"\d", normalized)
    return ProductDescription(text, kind, head, context, unchanged)


def product_evidence(request: ProductDescription, candidate: ProductDescription) -> str | None:
    """Return exact description evidence, plausible product evidence, or no candidate."""
    if request.kind and candidate.kind:
        if not (same_type(request.kind, candidate.kind) or same_type(candidate.kind, request.kind)):
            return None
        specific = request.kind not in _GENERIC and candidate.kind not in _GENERIC
    elif request.head and request.head == candidate.head:
        specific = request.head not in _GENERIC
    else:
        return None
    if not specific and not request.context & candidate.context:
        return None
    return "exact" if request.text == candidate.text else "possible"


def product_line(line: dict) -> dict:
    """Apply the same admissibility rules when replaying earlier stored candidates."""
    candidates = line.get("candidates") or []
    if all("product_evidence" in candidate for candidate in candidates):
        return line
    request = describe_product(line["tender_name"])
    filtered = []
    for candidate in candidates:
        description = describe_product(candidate["name"])
        if evidence := product_evidence(request, description):
            filtered.append({**candidate, "product_evidence": evidence})
    primary = filtered[0] if filtered else None
    clean_score = (primary and primary["id"] == candidates[0]["id"] and request.unchanged
                   and describe_product(primary["name"]).unchanged)
    return {**line, "candidates": filtered, "primary_score": line.get("primary_score") if clean_score else None}
