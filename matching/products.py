"""Product types and attributes that can be read from catalogue and tender titles."""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

from matching.attributes import normalize, parse_line


def product_text(text: str) -> str:
    norm = normalize(unicodedata.normalize("NFKC", text))
    return re.sub(r"(?<=\d),(?=\d)", ".", norm)


_LID = r"\bкрышк[аиу]\b(?:\s+(?:пластмассов\w*|пластиков\w*|всасывающ\w*|для|к)){0,3}\s+"
_PART_LIDS = (
    ("крышка высевающего аппарата", _LID + r"высевающ"),
    ("крышка фильтра", _LID + r"фильтр"),
    ("крышка вентилятора", _LID + r"вентилятор"),
    ("крышка бункера", _LID + r"бункер"),
    ("крышка дозатора", _LID + r"дозатор"),
    ("крышка бака", _LID + r"бак(?:а|ов|у)\b"),
    ("крышка редуктора", _LID + r"редуктор"),
    ("крышка подшипника", _LID + r"подшипник"),
    ("крышка корпуса", _LID + r"корпус"),
)
_TYPES = _PART_LIDS + (
    ("щётка стеклоочистителя", r"щетк\w*\s+стеклоочистител|\bдворник\w*"),
    ("нож сельхозмашины", r"нож\w*\s+(?:сошник|косилк|измельчител)|нож\w*.*\bкукуруз\w*.*\bсошник"),
    ("рукав оборудования", r"рукав\w*.*(?:гидравл|семяпровод|напорн|воздуховод|полиуретан)"),
    ("лабораторная посуда", r"(?:стакан|чаш|банка).*(?:лаборатор|со шкал|со шк\.|мерн|выпарн|промывалк)|мензурк"),
    ("офисная бумага", r"бумаг\w*.*(?:офисн|для принтер|для копир)|офисн\w*\s+бумаг"),
    ("специальные перчатки", r"перчат\w*.*(?:диэлектр|антивибрац|кольчуж)|(?:диэлектр|антивибрац)\w*\s+перчат"),
    ("медицинские салфетки", r"салфет\w*.*(?:активтекс|\bстер\b|\bстерильн)|\bстерильн\w*\s+салфет"),
    ("стеклоомывающая жидкость", r"стеклоомыва|незамерзай|омыват\w*\s+стек"),
    ("насадка для швабры", r"(?:насадк|сменн).*(?:швабр|моп\b)|швабр\w*.*насадк"),
    ("мыло-пена", r"мыло\s*-?\s*пен|пен\w*\s+для\s+сенсорн"),
    ("мыло", r"\bмыло\b|\bsoap\b"),
    ("туалетная бумага", r"бумаг\w*.*туалетн|туалетн\w*.*бумаг"),
    ("бумажные полотенца", r"полотен\w*.*(?:бумажн|сложени|\bцв\b)|бумажн\w*\s+полотен"),
    ("антисептик", r"антисепт|дезинфицир\w*\s+средств|средств\w*.*дезинфекц"),
    ("диспенсер", r"диспенсер|дозатор"),
    ("салфетки", r"салфет"),
    ("тряпка", r"тряпк|ветош"),
    ("губка для посуды", r"(?:губк|мочалк).*(?:посуд|мойки посуд)"),
    ("губка", r"губк"),
    ("для посуды", r"мытья\s+посуд|(?:средств|моющ).*для\s+посуд|\bfairy\b|\bфейри\b"),
    ("для стирки", r"для\s+стирк|стиральн\w*\s+порош|персил|\bariel\b|\btide\b"),
    ("отбеливатель", r"отбелив|пятновывод|белизн"),
    ("для стёкол", r"(?:средств|очист|моющ).*(?:стекол|д/стек|зеркал|окон)|clean glass"),
    ("для пола", r"(?:средств|очист|моющ).*(?:\bпола\b|\bполов\b)|\bчистый пол\b|floor"),
    ("для сантехники", r"(?:средств|чистящ|гель).*(?:сан\w*техник|туалет|унитаз)|domestos|доместос|\bсанокс\b|туалетн\w*\s+утенок|\bчистин\b.*санитар"),
    ("чистящее средство", r"чистящ|моющ\w*\s+средств|средств\w*\s+моющ|\bпемолюкс\b|\bcomet\b|\bcif\b"),
    ("освежитель", r"освежител|нейтрализатор запах"),
    ("перчатки", r"перчат"),
    ("рукавицы", r"рукавиц"),
    ("бахилы", r"бахил"),
    ("подгузники", r"подгуз|\bpampers\b"),
    ("шампунь", r"шампун"),
    ("зубная паста", r"зубн\w*.*паст|паст\w*.*зубн"),
    ("маска", r"маск\w*.*(?:медицин|одноразов|защит)"),
    ("ёршик для бутылок", r"\bерш\w*.*бутыл|бутыл\w*.*\bерш"),
    ("ёршик для унитаза", r"\bерш\w*.*унитаз|унитаз\w*.*\bерш"),
    ("полироль", r"полирол"),
    ("холстопрошивное полотно", r"холстопрошив|\bхпп\b"),
    ("силиконовая смазка", r"силикон\w*\s+смазк|смазк\w*\s+силикон"),
    ("для очистки труб", r"(?:очист|прочист|засор).*(?:канализац|\bтруб\b)|\bчистые трубы\b"),
    ("для удаления жира", r"шуманит|жироудал|для чистки плит"),
    ("для удаления налёта", r"(?:очист|удален).*(?:известков\w+\s+налет|налет\w*.*ржав)|\bcillit\b|\bсиллит\b"),
    ("черенок", r"\bчерен(?:ок|к\w*)\b|\bрукоятк\w*\s+(?:для|деревян)"),
    ("мусорные мешки", r"(?:меш(?:ок|к\w*)|пакет\w*).*(?:мусор|отход)"),
    ("пакет", r"пакет"),
    ("мешок", r"\bмеш(?:ок|к\w*)\b"),
    ("плёнка", r"пленк"),
    ("стакан", r"стакан"),
    ("вилка", r"\bвил(?:ка|ки|ок|ку)\b"),
    ("ложка", r"\bлож(?:ка|ки|ек|ку)\b"),
    ("крышка", r"\bкрышк[аиу]\b|\bкрышек\b"),
    ("ёмкость", r"(?:контейнер|ланч.?бокс|\bбанк[аиу]\b|бутылк)"),
    ("тарелка", r"тарел"),
    ("нож", r"\bнож(?:и|а|ей)?\b"),
    ("щётка", r"\bщет(?:ка|ки|ок|ку|кой)\b"),
    ("швабра", r"швабр|\bмоп\b"),
    ("веник", r"веник"),
    ("ведро", r"\bвед(?:ро|ра|ер|ром)\b"),
    ("совок", r"совок|совк"),
)
_COMPILED = tuple((kind, re.compile(pattern)) for kind, pattern in _TYPES)
_PROTECTED_TYPES = frozenset(kind for kind, _ in _PART_LIDS) | frozenset({
    "щётка стеклоочистителя", "нож сельхозмашины", "рукав оборудования",
    "лабораторная посуда", "офисная бумага", "специальные перчатки", "медицинские салфетки",
})
_BROAD_TYPES = frozenset({"крышка", "нож", "щётка", "диспенсер", "ёмкость", "стакан", "пакет", "мешок", "плёнка"})
_TYPE_PARENTS = {
    "мешок": {"мусорные мешки"},
    "пакет": {"мусорные мешки"},
    "губка": {"губка для посуды"},
    "чистящее средство": {"для стёкол", "для пола", "для сантехники"},
}
_OUTSIDE = re.compile(
    r"^(?:гсо\b|болт\w*|гайк\w*|шпильк\w*|заклеп\w*|флан\w*|"
    r"клапан\w*|задвиж\w*|шестер\w*|сверл\w*|подшип\w*|втулк\w*|"
    r"трансформатор\w*|резистор\w*|кабел\w*|манометр\w*|"
    r"дос(?:ка|ки|ок)\b|грунтовк\w*|цемент\w*|поковк\w*|"
    r"коробк\w*\s+монтажн|короб\w*\s+с крышк\w*\s+ta-|"
    r"демонтаж\w*|клининг\w*|грузоперевоз\w*|монтаж\s+(?:замк|двер|окон|труб|свет|плинт|обору|розет))"
    r"|\b(?:сплав\w*\s+марки|поковк\w*|твердосплав\w*|кпср|чистовой р-р детали)\b"
)
_LEADING_CODE = re.compile(r"^(?:\S*\d\S*\s+){1,2}")
_SHORT_SEEDER = re.compile(r"\bкрышк\w*.*\bвысев\.(?:\s*\d|\s*\w+\d)")
_UNCLEAR_ATTACHMENT = re.compile(r"\bкрышк\w*.*(?:\bвысев\.\s*$|\bс чехл)|^крышк[аиу]\s+\d{5,}$")
_ALPHABETIC = re.compile(r"[а-яa-z]+")


@lru_cache(maxsize=32_768)
def product_type(norm: str) -> str | None:
    if _SHORT_SEEDER.search(norm):
        return "крышка высевающего аппарата"
    for kind, pattern in _COMPILED:
        if pattern.search(norm):
            return kind
    return None


def same_type(request: str | None, candidate: str | None) -> bool:
    return bool(request and candidate and (request == candidate or candidate in _TYPE_PARENTS.get(request, ())))


def protected_type(kind: str | None) -> bool:
    return kind in _PROTECTED_TYPES


def outside_type(norm: str) -> bool:
    return bool(_OUTSIDE.search(norm) or _OUTSIDE.search(_LEADING_CODE.sub("", norm)))


def ambiguous_type(norm: str, kind: str | None) -> bool:
    if _UNCLEAR_ATTACHMENT.search(norm):
        return True
    if kind == "крышка":
        return False
    return kind in _BROAD_TYPES and (
        len(_ALPHABETIC.findall(norm)) <= 1 or kind in {"нож", "щётка"}
    )


_NUMBER = r"\d+(?:\.\d+)?"
_MEASURES = {
    "объём": ((r"мл|ml|миллилитр\w*", 1), (r"л|l|литр\w*", 1000)),
    "масса": ((r"г|гр|g|грамм\w*", 1), (r"кг|kg", 1000)),
    "толщина": ((r"мкм|мкр", 1),),
    "слойность": ((r"(?:х\s*-\s*)?сл(?:ой\w*|оев)?", 1),),
    "число листов": ((r"лист(?:ов|а)?", 1),),
}
_MEASURE_RE = {
    label: [(re.compile(rf"(?<![\d.])({_NUMBER})\s*(?:{units})(?![а-яa-z/])"), factor)
            for units, factor in specs]
    for label, specs in _MEASURES.items()
}
_PACK = re.compile(rf"(?<![\d.])({_NUMBER})\s*(шт|пар)(?![а-яa-z])")
_SIZE = re.compile(r"\b(?:размер\w*|раз)\s*[:.]?\s*((?:[хx]{0,3}[ls]|[mм])(?:\s*[,/]\s*(?:[хx]{0,3}[ls]|[mм]))*)(?![a-zа-я])")
_DIMENSIONS = re.compile(rf"(?<![\w.])({_NUMBER})\s*[xх×*]\s*({_NUMBER})(?:\s*[xх×*]\s*({_NUMBER}))?\s*\)?\s*(мм|см)\b")
_TEMP = re.compile(r"(?<!\d)[-−]\s*(\d{1,2})\s*(?:°\s*[сc]|град\w*|гр\.?|[сc])(?![а-яa-z])")
_DENSITY = re.compile(rf"(?<![\d.])({_NUMBER})\s*г(?:р)?\.?\s*/\s*(?:м[2²]|м\.?\s*кв|кв\.?\s*м)")
_ROLL_LENGTH = re.compile(rf"(?<![\d.])({_NUMBER})\s*м(?:етр\w*)?(?![а-яa-z/])")
_POLYMER = re.compile(r"\b(?:пвд|пнд|пэт|пвх)\b")
_STERILE = re.compile(r"\bстерильн\w*|\bстер\b")
_NON_STERILE = re.compile(r"\bне\s*стерильн")


@lru_cache(maxsize=32_768)
def specifications(norm: str, kind: str | None) -> dict[str, frozenset[float | str | tuple[float, ...]]]:
    values: dict[str, frozenset] = {}
    dens = _DENSITY.findall(norm)
    if dens:
        values["плотность"] = frozenset(map(float, dens))
        norm = _DENSITY.sub(" ", norm)
    if kind == "стеклоомывающая жидкость":
        temps = frozenset(-float(item) for item in _TEMP.findall(norm))
        if temps:
            values["температура"] = temps
            norm = _TEMP.sub(" ", norm)
    if kind in {"туалетная бумага", "бумажные полотенца", "плёнка"}:
        lengths = frozenset(map(float, _ROLL_LENGTH.findall(norm)))
        if lengths:
            values["длина"] = lengths
    polymer = frozenset(_POLYMER.findall(norm))
    if polymer and kind in {"мусорные мешки", "мешок", "пакет", "плёнка", "ёмкость"}:
        values["материал"] = polymer
    for label, patterns in _MEASURE_RE.items():
        found = frozenset(float(raw) * factor for pattern, factor in patterns for raw in pattern.findall(norm))
        if found:
            values[label] = found
    pack = frozenset(float(count) * (2 if unit == "пар" and kind in {"перчатки", "рукавицы", "бахилы"} else 1)
                     for count, unit in _PACK.findall(norm))
    if pack:
        values["упаковка"] = pack
    dimensions = frozenset(
        tuple(float(value) * (10 if unit == "см" else 1) for value in (a, b, c) if value)
        for a, b, c, unit in _DIMENSIONS.findall(norm)
    )
    if dimensions:
        values["размеры"] = dimensions
    if kind in {"перчатки", "специальные перчатки", "рукавицы", "бахилы"}:
        parsed = parse_line(norm)
        for label, value in (("материал", parsed.polymer or parsed.material), ("покрытие", parsed.coating)):
            if value:
                values[label] = frozenset({value})
        sizes = frozenset(item.upper().replace("М", "M").replace("Х", "X") for match in _SIZE.findall(norm)
                          for item in re.split(r"\s*[,/]\s*", match))
        if sizes:
            values["размер"] = sizes
    if _NON_STERILE.search(norm):
        values["стерильность"] = frozenset({"нестерильный"})
    elif _STERILE.search(norm):
        values["стерильность"] = frozenset({"стерильный"})
    return values


_EAN = re.compile(r"(?<!\d)(?:\d{13}|\d{8})(?!\d)")
_ARTICLE = re.compile(r"\b(?:артикул|арт)\s*[.:№#-]*\s*([а-яa-z0-9][а-яa-z0-9_/-]{3,})\b")


def ean_codes(norm: str) -> set[str]:
    return {code for code in _EAN.findall(norm)
            if sum(int(digit) * (1 if i % 2 == 0 else 3) for i, digit in enumerate(reversed(code))) % 10 == 0}


def article_codes(norm: str) -> set[str]:
    return {code for code in _ARTICLE.findall(norm) if any(char.isdigit() for char in code)}
