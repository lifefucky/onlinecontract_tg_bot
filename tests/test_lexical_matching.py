from matching.catalog import Sku
from matching.lexical import LexicalMatcher, parse_product, sheet_topic


def sku(name, category):
    return Sku(name=name, name_norm=name.casefold(), sheet="price", ean="4607074660046", price=None, category=category)


def test_head_blocks_parts_even_when_code_or_dependent_noun_matches():
    matcher = LexicalMatcher([
        sku("Крышка пластиковая для стакана", "посуда одноразовая"),
        sku("Шампунь для волос 500 мл", "уход за волосами"),
    ])
    assert parse_product("Прокладка крышки шестерни распредвала").head == "прокладка"
    assert matcher.match("Фильтр синусный 4607074660046", sheet_topic("Электрооборудование")).sku is None
    assert matcher.match("Крышка для стакана", sheet_topic("Запасные части на трактор")).sku is None
    assert matcher.match("Крышки для стакана", sheet_topic("Одноразовые крышки для стаканов")).sku is not None


def test_mixed_title_allows_its_household_category_and_distinguishes_volume():
    matcher = LexicalMatcher([sku("Мыло жидкое 1 л", "мыло"), sku("Шампунь для волос", "уход за волосами")])
    topic = sheet_topic("Ветеринарные товары и моющие средства")
    assert matcher.match("Мыло жидкое 1000 мл", topic).differences == ()
    assert matcher.match("Мыло жидкое 500 мл", topic).differences == ("объём",)
    assert matcher.match("Шампунь для волос", topic).sku is None


def test_title_lists_and_full_ppe_name_are_recognized():
    assert sheet_topic("Поставка средств индивидуальной защиты").supports("перчатки")
    assert sheet_topic("Поставка туалетной бумаги и перчаток").supports("перчатки")
    unknown = sheet_topic("Конкурсный лист № 123")
    assert unknown.permits("перчатки") and not unknown.supports("перчатки")
