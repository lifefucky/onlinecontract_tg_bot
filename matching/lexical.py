"""Conservative product dictionary for replaying and explaining procurement matches."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache

from pymorphy3 import MorphAnalyzer

from matching.catalog import Sku
from matching.products import ean_codes, product_text, specifications


@dataclass(frozen=True)
class ProductType:
    name: str
    category: str
    heads: frozenset[str]
    context: frozenset[str] = frozenset()


def _type(name: str, category: str, heads: str, context: str = "") -> ProductType:
    return ProductType(name, category, frozenset(heads.split()), frozenset(context.split()))


PRODUCT_TYPES = (
    _type("туалетная бумага", "бумажная продукция", "бумага", "туалетный"),
    _type("бумажные полотенца", "бумажная продукция", "полотенце", "бумажный"),
    _type("губка для посуды", "уборочный инвентарь", "губка", "посуда"),
    _type("для посуды", "средства для посуды", "средство жидкость гель таблетка", "посуда посудомоечный"),
    _type("для стирки", "средства для стирки", "средство порошок гель капсула", "стирка стиральный"),
    _type("отбеливатель", "средства для стирки", "отбеливатель пятновыводитель"),
    _type("чистящее средство", "чистящие средства", "средство гель порошок очиститель жидкость", "чистящий мытьё мытье уборка сантехника окно пол обезжиривание моющий"),
    _type("отбеливатель", "чистящие средства", "отбеливатель пятновыводитель"),
    _type("средство от насекомых", "средства от насекомых", "репеллент инсектицид спрей аэрозоль", "комар таракан муха моль клещ"),
    _type("освежитель", "освежители воздуха", "освежитель ароматизатор", "воздух помещение"),
    _type("зубная паста", "уход за полостью рта", "паста", "зубной"),
    _type("зубная щётка", "уход за полостью рта", "щётка", "зубной"),
    _type("шампунь", "уход за волосами", "шампунь"),
    _type("бальзам для волос", "уход за волосами", "бальзам кондиционер маска", "волос"),
    _type("мыло", "мыло", "мыло"),
    _type("антисептик", "антисептики", "антисептик дезинфектант"),
    _type("крем", "уход за кожей", "крем лосьон", "кожа рука лицо тело"),
    _type("гель для душа", "уход за кожей", "гель", "душ"),
    _type("дезодорант", "уход за кожей", "дезодорант антиперспирант"),
    _type("перчатки", "перчатки", "перчатка рукавица"),
    _type("бахилы", "бахилы", "бахила"),
    _type("подгузники", "подгузники", "подгузник"),
    _type("салфетки", "салфетки", "салфетка"),
    _type("тряпка", "уборочный инвентарь", "тряпка ветошь"),
    _type("губка", "уборочный инвентарь", "губка"),
    _type("щётка", "уборочный инвентарь", "щётка ёршик", "уборка пол унитаз чистка"),
    _type("веник", "уборочный инвентарь", "веник метла"),
    _type("швабра", "уборочный инвентарь", "швабра"),
    _type("мусорные мешки", "пакеты и мешки", "мешок пакет", "мусор отход"),
    _type("мешок из ткани", "пакеты и мешки", "мешок", "бязевый тканевый холщовый"),
    _type("пакет", "пакеты и мешки", "пакет"),
    _type("мешок", "пакеты и мешки", "мешок"),
    _type("термоусадочная плёнка", "фольга и пленка", "плёнка", "термоусадочный термоусадка"),
    _type("пищевая плёнка", "фольга и пленка", "плёнка", "пищевой"),
    _type("стрейч-плёнка", "фольга и пленка", "плёнка", "стрейч стретч"),
    _type("плёнка", "фольга и пленка", "плёнка"),
    _type("фольга", "фольга и пленка", "фольга"),
    _type("стакан", "посуда одноразовая", "стакан", "одноразовый бумажный пластиковый напиток"),
    _type("тарелка", "посуда одноразовая", "тарелка", "одноразовый бумажный пластиковый"),
    _type("крышка", "посуда одноразовая", "крышка", "стакан тарелка ланчбокс посуда пищевой"),
    _type("ложка", "посуда одноразовая", "ложка", "одноразовый чайный пластиковый столовый"),
    _type("маска", "маски", "маска", "медицинский одноразовый защитный"),
    _type("диспенсер", "диспенсеры", "диспенсер дозатор", "мыло салфетка полотенце"),
)

_WORDS = re.compile(r"(?<!\w)[а-яё]+(?:[-–][а-яё]+)?(?!\w)", re.IGNORECASE)
_LEAD = frozenset("поставка закупка приобретение покупка наименование товар позиция партия договор право материал".split())
_IGNORED = frozenset("в на для с к по из под арт артикул гост ту шт упак мл мкм размер марка серия класс".split())
_ATTACHMENT = frozenset("распредвал двигатель редуктор фильтр подшипник трактор комбайн конвейер гидравлика дефектоскопия шнек полиграфия колонна".split())
_OFF_TOPIC = frozenset("запчасть комплектующий металлопрокат строительство строительный электрооборудование электроматериал электротехнический мебель удобрение ветеринарный нефтяной полиграфия ремонт монтаж дефектоскопия".split())
_THEMES = {
    "упаковочный": {"фольга и пленка", "пакеты и мешки", "посуда одноразовая"},
    "моющий": {"чистящие средства", "средства для посуды", "средства для стирки", "мыло"},
    "сиз": {"перчатки", "маски", "бахилы"},
    "уборка": {"уборочный инвентарь", "чистящие средства", "пакеты и мешки"},
}
_BROAD = frozenset("хозтовар хозтовары хозяйственный расходный тмц".split())
_ALIASES = {"мыло-крем": "мыло", "крем-мыло": "мыло", "мыло-пена": "мыло", "сиз": "сиз"}
_SALES_UNIT = re.compile(r"\([^)]*(?:цена|стоимость)\s+за\s[^)]*\)")
_GLOVE_REQUIREMENTS = (
    frozenset({"утеплённый", "теплостойкий", "термостойкий"}),
    frozenset({"диэлектрический", "антивибрационный"}),
)


@lru_cache(maxsize=1)
def _morph() -> MorphAnalyzer:
    return MorphAnalyzer()


@lru_cache(maxsize=8192)
def _word(token: str) -> tuple[str, str | None]:
    if token in _ALIASES:
        return _ALIASES[token], "NOUN"
    parse = _morph().parse(token)[0]
    return parse.normal_form, parse.tag.POS


@dataclass(frozen=True)
class ProductText:
    head: str | None
    lemmas: frozenset[str]


def parse_product(text: str) -> ProductText:
    nouns = []
    lemmas = set()
    for token in _WORDS.findall(text.casefold()):
        if token in {"стрейч-плёнка", "стрейч-пленка", "стретч-плёнка", "стретч-пленка"}:
            nouns.append("плёнка")
            lemmas.update({"плёнка", "стрейч"})
            continue
        lemma, pos = _word(token)
        if lemma in _IGNORED or lemma in _LEAD:
            continue
        if pos in {"NOUN", "ADJF", "PRTF"}:
            lemmas.add(lemma)
        if pos == "NOUN":
            nouns.append(lemma)
    head = nouns[0] if nouns else None
    if {"часть", "запасный"} <= lemmas:
        lemmas.add("запчасть")
    return ProductText(head, frozenset(lemmas))


def product_types(parsed: ProductText) -> tuple[ProductType, ...]:
    matches = tuple(item for item in PRODUCT_TYPES if parsed.head in item.heads
                    and (not item.context or item.context & parsed.lemmas))
    specific = tuple(item for item in matches if item.context)
    return specific or matches


@dataclass(frozen=True)
class Topic:
    categories: frozenset[str]
    off_topic: bool
    broad: bool

    def supports(self, category: str) -> bool:
        return category in self.categories or (self.broad and not self.off_topic)

    def permits(self, category: str) -> bool:
        return self.supports(category) or (not self.off_topic and not self.categories)


def sheet_topic(title: str) -> Topic:
    parsed = parse_product(title)
    categories = {kind.category for kind in product_types(parsed)}
    for part in re.split(r"\s+(?:и|а также)\s+|[,;]", title):
        categories.update(kind.category for kind in product_types(parse_product(part)))
    themes = set(parsed.lemmas)
    if {"индивидуальный", "защита"} <= themes:
        themes.add("сиз")
    for lemma in themes & _THEMES.keys():
        categories.update(_THEMES[lemma])
    return Topic(frozenset(categories), bool(parsed.lemmas & _OFF_TOPIC), bool(parsed.lemmas & _BROAD))


@dataclass(frozen=True)
class LexicalMatch:
    head: str | None
    product_type: str | None
    sku: Sku | None
    reason: str
    differences: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()


class LexicalMatcher:
    def __init__(self, skus: list[Sku], *, disabled: frozenset[str] = frozenset()) -> None:
        self.index: dict[ProductType, list[tuple[Sku, ProductText]]] = defaultdict(list)
        for sku in skus:
            if sku.category.casefold() in disabled:
                continue
            parsed = parse_product(sku.name)
            for kind in product_types(parsed):
                if sku.category == kind.category:
                    self.index[kind].append((sku, parsed))

    def match(self, position: str, topic: Topic) -> LexicalMatch:
        parsed = parse_product(position)
        types = product_types(parsed)
        if parsed.lemmas & _ATTACHMENT:
            return LexicalMatch(parsed.head, None, None, "назначение вне бытового ассортимента")
        if not types:
            return LexicalMatch(parsed.head, None, None, "главное слово или назначение вне словаря")
        allowed = [kind for kind in types if topic.permits(kind.category)]
        if not allowed:
            return LexicalMatch(parsed.head, types[0].name, None, "категория противоречит теме листа")
        norm = product_text(position)
        codes = ean_codes(norm)
        ranked = []
        for kind in allowed:
            spec_kind = "плёнка" if kind.name.endswith("плёнка") else kind.name
            requested = specifications(norm, spec_kind)
            for sku, candidate in self.index[kind]:
                specs = specifications(_SALES_UNIT.sub("", product_text(sku.name)), spec_kind)
                differences = tuple(field for field in requested.keys() & specs.keys()
                                    if not requested[field] & specs[field])
                missing = set(requested.keys() - specs.keys())
                if kind.name == "перчатки" and any(
                    requirements & parsed.lemmas and not requirements & parsed.lemmas & candidate.lemmas
                    for requirements in _GLOVE_REQUIREMENTS
                ):
                    missing.add("защитное исполнение")
                common = (parsed.lemmas & candidate.lemmas) - kind.heads
                rank = (len(common), not differences, sku.ean in codes, -len(missing),
                        -len(candidate.lemmas - parsed.lemmas))
                ranked.append((rank, LexicalMatch(parsed.head, kind.name, sku, "тип и тема совпали",
                                                 tuple(sorted(differences)), tuple(sorted(missing)))))
        if not ranked:
            return LexicalMatch(parsed.head, allowed[0].name, None, "в разделе прайса нет товара этого типа")
        return max(ranked, key=lambda row: row[0])[1]
