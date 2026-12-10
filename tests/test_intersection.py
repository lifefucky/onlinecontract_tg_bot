"""Hash, card text, shown-procedure ledger, and match-poll failure notices."""

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from aiogram.types import CallbackQuery, Chat, Message, User
from sqlalchemy import select

import jobs.intersection_feed as intersection_feed
from db.models import MatchMessage
from db.repositories import kv, labels, shown, users
from db.schemas.user import UserStart
from db.session import bind_engine, create_async_engine_from_url, get_session_maker, init_db_schema, reset_engine
from jobs.intersection_feed import (
    SEEN_PROCEDURES_KEY,
    active_list_trusted,
    load_seen_procedure_ids,
    match_poll_interval_seconds,
    match_poll_loop,
    next_seen_ids,
    notify_match_admins,
    parse_procedure_ids,
    poll_new_matches,
    post_match_records,
    resolve_baseline,
    save_seen_procedure_ids,
    select_new_procedures,
    select_unseen,
)
from jobs.match_cards import content_hash, format_match_card, format_match_details, match_card_keyboard
from matching.evaluation import runtime
from tgbot.user import on_match_view


@pytest.fixture(autouse=True)
def _isolate_database_url():
    prev = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
    yield
    if prev is None:
        os.environ.pop("DATABASE_URL", None)
    else:
        os.environ["DATABASE_URL"] = prev
    reset_engine()


@pytest.fixture(autouse=True)
async def _ready_memory_db(_isolate_database_url):
    """Poll tests look up started users before they open a session themselves."""
    reset_engine()
    engine = create_async_engine_from_url(os.environ["DATABASE_URL"])
    bind_engine(engine)
    await init_db_schema(engine)
    yield
    reset_engine()


@pytest.fixture
async def session():
    reset_engine()
    engine = create_async_engine_from_url(os.environ["DATABASE_URL"])
    bind_engine(engine)
    await init_db_schema(engine)
    maker = get_session_maker()
    async with maker() as db_session:
        yield db_session
        await db_session.commit()


@pytest.fixture
def matcher_runtime_db(tmp_path, monkeypatch):
    for key in runtime.ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(runtime, "storage_path", lambda: tmp_path / "evaluation.sqlite3")
    config = tmp_path / "matching.toml"
    config.write_text('schema_version = 1\nmode = "legacy"\n')
    monkeypatch.setattr(runtime, "DELIVERY_POLICY_PATH", config)
    return config


def _record(**overrides):
    record = {
        "bucket": "fit",
        "procedure_id": 588845,
        "link": "https://onlinecontract.ru/tenders/588845",
        "owner": 'АО "ЗАВОД"',
        "name": "Перчатки <СИЗ>",
        "trade_window": {"start": "23.10.2026 10:00", "end": "23.10.2026 11:00"},
        "categories": ["перчатки", "пакеты"],
        "in_scope": 1,
        "line_count": 2,
        "closeness": 0.81,
        "lines": [
            {
                "tender_name": "Перчатки х/б",
                "qty": 12000,
                "unit": "Шт.",
                "relation": "in_scope",
                "category": "перчатки",
                "similar": ["Перчатки х/б 10 класс", "Перчатки х/б эконом"],
            },
            {"tender_name": "Микроволновка", "qty": 1, "unit": "шт", "relation": "out_of_scope"},
        ],
    }
    record.update(overrides)
    return record


def test_content_hash_ignores_out_of_catalog_and_changes_with_qty():
    left = content_hash(_record())
    right = content_hash(_record())
    assert left == right
    changed = _record()
    changed["lines"][0]["qty"] = 1
    assert content_hash(changed) != left
    extra_noise = _record()
    extra_noise["lines"].append(
        {"tender_name": "Холодильник", "qty": 2, "unit": "шт", "relation": "out_of_scope"}
    )
    assert content_hash(extra_noise) == left


def test_select_unseen_skips_known_procedure_even_when_lines_change():
    record = _record()
    known = {588845}
    assert select_unseen([record], known) == []
    changed = _record()
    changed["lines"][0]["qty"] = 1
    assert content_hash(changed) != content_hash(record)
    assert select_unseen([changed], known) == []
    fresh = _record(procedure_id=1, bucket="borderline", categories=["мыло"], in_scope=1, line_count=1)
    pending = select_unseen([record, fresh, {"bucket": "drop", "procedure_id": 9}], known)
    assert [item["procedure_id"] for item in pending] == [1]
    assert len(select_unseen([fresh, fresh], set())) == 1


def test_card_summary_and_details_have_separate_readable_blocks():
    record = _record(
        owner='АО "ЗАВОД" <script>', link="https://onlinecontract.ru/tenders/588845?a=1&b=2",
        name="Хозяйственные товары <СИЗ>", useNDS=1, nds=20,
        ownerSrok="Постоплата", ownerSklad="10 рабочих дней",
    )
    summary = format_match_card(record)
    details, pages = format_match_details(record, 1)
    assert pages == 1
    assert 'href="https://onlinecontract.ru/tenders/588845?a=1&amp;b=2"' in summary
    assert "Хозяйственные товары &lt;СИЗ&gt; · №588845</a></b>\n\n" in summary
    assert "<b>Заказчик</b> — АО &quot;ЗАВОД&quot; &lt;script&gt;" in summary
    assert "<b>Приём предложений до</b> — 23 октября 2026, 11:00" in summary
    assert "20 %\n\n<b>Оплата</b> — Постоплата\n<b>Поставка</b> — 10 рабочих дней" in summary
    assert "Перчатки х/б" not in summary
    assert "Совпадения с прайсом</b>\n\n<b>Перчатки х/б</b>" in details
    assert "<b>В прайсе</b> — Перчатки х/б 10 класс" in details
    assert "Микроволновка" not in details
    assert "Постоплата" not in details


def test_card_omits_blank_values_and_paginates_without_losing_positions():
    from html import unescape
    import re

    assert format_match_card(_record(name=" ", owner=" ", trade_window={}, useNDS=None)) == (
        '<b><a href="https://onlinecontract.ru/tenders/588845">Конкурсный лист · №588845</a></b>'
    )
    line = dict(_record()["lines"][0], tender_name="👋<& " * 200, sku_missing=["размер"])
    record = _record(lines=[line] * 3 + [dict(line, tender_name="Последняя позиция")])
    details, pages = format_match_details(record, 1)
    visible = unescape(re.sub(r"<[^>]+>", "", details))
    assert len(visible.encode("utf-16-le")) // 2 < 4096
    assert pages == 2
    assert details.count("<b>В прайсе</b>") == 3
    assert "\n\n<b>👋&lt;&amp;" in details
    assert "<b>Уточнить</b> — размер" in details
    assert "Последняя позиция" in format_match_details(record, 2)[0]


@pytest.mark.asyncio
async def test_match_view_toggles_the_same_persisted_card(session, monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "20")
    edited = []

    async def edit(message, text, **kwargs):
        edited.append((message.message_id, text, kwargs))

    async def answer(query, *args, **kwargs):
        assert not kwargs.get("show_alert")

    monkeypatch.setattr(Message, "edit_text", edit)
    monkeypatch.setattr(CallbackQuery, "answer", answer)
    record = _record()
    digest = content_hash(record)
    await labels.save_offer(session, record, content_hash=digest)
    message = Message(message_id=7, date=datetime.now(timezone.utc), chat=Chat(id=20, type="private"))
    owner = User(id=20, is_bot=False, first_name="Владелец")
    button = match_card_keyboard(record["procedure_id"], digest).inline_keyboard[0][0]
    query = CallbackQuery(id="a", from_user=owner, chat_instance="chat", message=message, data=button.callback_data)
    await on_match_view(query, session)
    expanded = edited[0][2]["reply_markup"]
    assert edited[0][0] == 7
    assert "Перчатки х/б" in edited[0][1] and "Микроволновка" not in edited[0][1]
    assert edited[0][2]["link_preview_options"].is_disabled
    assert expanded.inline_keyboard[0][0].text == "Подходит"
    back = expanded.inline_keyboard[-1][0]
    await on_match_view(query.model_copy(update={"data": back.callback_data}), session)
    assert edited[1][0] == 7 and edited[1][1] == format_match_card(record)


def test_public_record_carries_vat_and_shared_terms(tmp_path, monkeypatch):
    import matching.match as match
    import matching.tenders as tenders

    cache = tmp_path / "cache"
    folder = cache / "positions"
    folder.mkdir(parents=True)
    monkeypatch.setattr(tenders, "CACHE_DIR", cache)
    same = {
        "data": [
            {
                "name": "Мыло",
                "totalCount": 1,
                "unit": "шт",
                "price": 10,
                "ownerSrok": " Постоплата не менее 60 дней ",
                "ownerSklad": "Разовая закупка",
            },
            {
                "name": "",
                "ownerSrok": "Постоплата не менее 60 дней",
                "ownerSklad": "Разовая закупка",
            },
        ]
    }
    mixed = {
        "data": [
            {"name": "А", "ownerSrok": "один", "ownerSklad": "апрель"},
            {"name": "Б", "ownerSrok": "два", "ownerSklad": "апрель"},
        ]
    }
    (folder / "5.json").write_text(json.dumps(same), encoding="utf-8")
    (folder / "6.json").write_text(json.dumps(mixed), encoding="utf-8")
    _positions, terms = tenders.fetch_positions([5, 6])
    assert terms[5] == {
        "ownerSrok": "Постоплата не менее 60 дней",
        "ownerSklad": "Разовая закупка",
    }
    assert terms[6] == {"ownerSklad": "апрель"}
    procedure = {
        "id": 5,
        "owner": {"name": 'АО "Тест"'},
        "name": "Хозяйственные товары",
        "useNDS": 1,
        "nds": 20,
        **terms[5],
    }
    lines = [{"relation": "in_scope", "tender_name": "Мыло", "category": "мыло", "embed_cosine": 0.8}]
    record = match._public_record(procedure, lines, "fit", 0.8)
    assert record["useNDS"] == 1
    assert record["nds"] == 20
    assert record["owner"] == 'АО "Тест"'
    assert record["ownerSrok"] == "Постоплата не менее 60 дней"
    assert record["ownerSklad"] == "Разовая закупка"
    assert "snapshot_date" not in record
    assert "shown_procedures" in record["show_ledger"]
    assert "bot_message_tracks" in record["show_ledger"]
    assert "не хранится" not in record["show_ledger"]
    no_vat = {"id": 6, "name": "x", **terms[6]}
    bare = match._public_record(no_vat, lines, "fit", 0.8)
    assert "useNDS" not in bare
    assert "nds" not in bare
    assert "ownerSrok" not in bare
    assert bare["ownerSklad"] == "апрель"


def test_select_new_procedures_skips_seen_and_duplicates():
    rows = [{"id": 1}, {"id": 2}, {"id": 2}, {"id": "x"}, {"id": 3}, {"id": True}]
    assert [row["id"] for row in select_new_procedures(rows, {2})] == [1, 3]


def test_resolve_baseline_prefers_stored_snapshot():
    seen, persist = resolve_baseline(None, {1, 2})
    assert seen == {1, 2} and persist
    seen, persist = resolve_baseline({1}, {1, 2, 9})
    assert seen == {1} and not persist
    seen, persist = resolve_baseline(set(), {5, 6})
    assert seen == set() and not persist
    seen, persist = resolve_baseline(None, None)
    assert seen == set() and persist


def test_active_list_trust_rejects_truncated_page():
    previous = set(range(500))
    assert active_list_trusted(previous, set(range(480, 980)))
    assert not active_list_trusted(previous, set(range(100)))
    assert not active_list_trusted(previous, set())
    assert active_list_trusted(set(), {1, 2, 3})


def test_next_seen_ids_keeps_failures_for_retry():
    assert next_seen_ids({1, 2, 3}, {2}) == {1, 3}


def test_parse_procedure_ids_rejects_bool():
    with pytest.raises(ValueError):
        parse_procedure_ids([True])


def test_match_poll_interval(monkeypatch):
    monkeypatch.setenv("MATCH_POLL_INTERVAL_MINUTES", "")
    assert match_poll_interval_seconds() == 15 * 60
    monkeypatch.setenv("MATCH_POLL_INTERVAL_MINUTES", "10")
    assert match_poll_interval_seconds() == 600
    monkeypatch.setenv("MATCH_POLL_INTERVAL_MINUTES", "0")
    assert match_poll_interval_seconds() == 15 * 60
    monkeypatch.setenv("MATCH_POLL_INTERVAL_MINUTES", "нет")
    assert match_poll_interval_seconds() == 15 * 60


@pytest.mark.asyncio
async def test_shown_ledger_remembers_procedure(session):
    assert await shown.known_keys(session, 7) == set()
    await shown.mark_shown(
        session,
        telegram_chat_id=7,
        procedure_id=588845,
        content_hash="abc",
        bucket="exact",
    )
    await shown.mark_shown(
        session,
        telegram_chat_id=7,
        procedure_id=588845,
        content_hash="def",
        bucket="exact",
    )
    known = await shown.known_keys(session, 7)
    assert known == {588845}
    assert await shown.known_keys(session, 8) == set()
    changed = _record()
    changed["lines"][0]["qty"] = 3
    assert select_unseen([changed], known) == []


@pytest.mark.asyncio
async def test_seen_snapshot_roundtrip(session):
    assert await load_seen_procedure_ids(session) is None
    await save_seen_procedure_ids(session, {3, 1})
    assert await load_seen_procedure_ids(session) == {1, 3}


@pytest.mark.asyncio
async def test_seen_snapshot_rejects_garbage(session):
    await kv.set_json(session, SEEN_PROCEDURES_KEY, {"nope": 1})
    with pytest.raises(ValueError):
        await load_seen_procedure_ids(session)


class RecordingBot:
    def __init__(self):
        self.sent: list[tuple[int, str]] = []
        self.markups: list[object] = []

    async def send_message(self, chat_id, text, reply_markup=None, **options):
        self.sent.append((int(chat_id), text))
        self.markups.append(reply_markup)
        return SimpleNamespace(message_id=len(self.sent), date=datetime.now(timezone.utc))


def _notices(bot: RecordingBot) -> list[str]:
    return [text for _chat, text in bot.sent if text.startswith("⚠️")]


@pytest.mark.asyncio
async def test_partial_match_preserves_actual_telegram_ids(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10")
    monkeypatch.setattr(intersection_feed, "SEND_GAP_SECONDS", 0)

    class PartialBot(RecordingBot):
        async def send_message(self, chat_id, text, reply_markup=None, **options):
            if "№3</a>" in text:
                raise RuntimeError("delivery failed")
            return await super().send_message(chat_id, text, reply_markup, **options)

    assert await post_match_records(PartialBot(), [_record(), _record(procedure_id=3)]) == (1, {3})
    async with get_session_maker()() as db:
        rows = (await db.scalars(select(MatchMessage).order_by(MatchMessage.telegram_message_id))).all()
        assert [(row.telegram_message_id, row.procedure_id, row.part_index) for row in rows] == [
            (1, 588845, 0),
        ]
        assert rows[0].batch_id
        assert await shown.known_keys(db, 10) == {588845}


def _assert_notice_is_safe(text: str) -> None:
    lowered = text.lower()
    assert "secret" not in lowered
    assert "token" not in lowered
    assert "openai" not in lowered
    assert "sk-" not in lowered
    assert "traceback" not in lowered


def _patch_poll(monkeypatch, *, stored, load, match=None):
    async def read_seen():
        if isinstance(stored, Exception):
            raise stored
        return stored

    saved: list[set[int]] = []

    async def write_seen(ids):
        saved.append(set(ids))

    async def read_state():
        return "same", "same"

    def live_state():
        return "same", "same"

    async def write_state(_fingerprint, _rules):
        return None

    async def warn(_bot):
        return None

    monkeypatch.setattr(intersection_feed, "_read_seen", read_seen)
    monkeypatch.setattr(intersection_feed, "_load_new_procedures", load)
    monkeypatch.setattr(intersection_feed, "_write_seen", write_seen)
    monkeypatch.setattr(intersection_feed, "_read_match_state", read_state)
    monkeypatch.setattr(intersection_feed, "_live_match_state", live_state)
    monkeypatch.setattr(intersection_feed, "_write_match_state", write_state)
    monkeypatch.setattr(intersection_feed, "_warn_stale_price", warn)
    if match is not None:
        def classify(procedures):
            fit, borderline, errors = match(procedures)
            return fit, borderline, errors, []

        monkeypatch.setattr(intersection_feed, "_match_procedures", classify)
    return saved


def _pipeline_error(message: str):
    from matching.errors import PipelineError

    return PipelineError(message)


async def _prepare_memory_db():
    reset_engine()
    engine = create_async_engine_from_url(os.environ["DATABASE_URL"])
    bind_engine(engine)
    await init_db_schema(engine)
    return get_session_maker()


@pytest.mark.asyncio
async def test_borderline_goes_only_to_owners(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "11")
    monkeypatch.setattr(intersection_feed, "SEND_GAP_SECONDS", 0)
    maker = await _prepare_memory_db()
    async with maker() as session:
        await users.register_start(session, UserStart(telegram_user_id=400, first_name="Глеб"))
        await session.commit()
    bot = RecordingBot()
    sent, failed = await post_match_records(bot, [_record(bucket="borderline")])
    assert sent == 1
    assert failed == set()
    assert [chat for chat, _text in bot.sent] == [11]
    assert bot.sent[0][1] == format_match_card(_record(bucket="borderline"))


@pytest.mark.asyncio
async def test_poll_rematches_all_when_the_price_fingerprint_changes(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10")

    def load(_seen):
        raise AssertionError("new-only path")

    def load_all():
        return [{"id": 1}, {"id": 2}], {1, 2}

    seen_calls = []

    def match(procedures):
        seen_calls.append([row["id"] for row in procedures])
        return [], [], set()

    saved = _patch_poll(monkeypatch, stored={1, 2}, load=load, match=match)

    async def read_state():
        return "old-file", "rules"

    def live_state():
        return "new-file", "rules"

    monkeypatch.setattr(intersection_feed, "_read_match_state", read_state)
    monkeypatch.setattr(intersection_feed, "_live_match_state", live_state)
    monkeypatch.setattr(intersection_feed, "_load_all_procedures", load_all)
    bot = RecordingBot()
    assert await poll_new_matches(bot) == 0
    assert seen_calls == [[1, 2]]
    assert saved == [{1, 2}]
    assert bot.sent == []


@pytest.mark.asyncio
async def test_missing_catalog_embeddings_warn_once_per_day(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10")
    await _prepare_memory_db()

    def load(_seen):
        return [{"id": 9}], {1, 9}

    def match(_procedures):
        from matching.errors import CatalogEmbedRequired

        raise CatalogEmbedRequired("not sent")

    _patch_poll(monkeypatch, stored={1}, load=load, match=match)
    first = RecordingBot()
    assert await poll_new_matches(first) == 0
    assert len(_notices(first)) == 1
    assert "эмбеддинг" in _notices(first)[0].lower()
    _assert_notice_is_safe(_notices(first)[0])
    second = RecordingBot()
    assert await poll_new_matches(second) == 0
    assert second.sent == []


@pytest.mark.asyncio
async def test_post_skips_procedure_already_shown(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10,11")
    monkeypatch.setattr(intersection_feed, "SEND_GAP_SECONDS", 0)
    maker = await _prepare_memory_db()
    async with maker() as session:
        await shown.mark_shown(
            session,
            telegram_chat_id=10,
            procedure_id=588845,
            content_hash="old-hash",
            bucket="exact",
        )
        await session.commit()

    changed = _record()
    changed["lines"][0]["qty"] = 7
    bot = RecordingBot()
    sent, failed = await post_match_records(bot, [changed])
    assert sent == 1
    assert failed == set()
    assert _notices(bot) == []
    assert [text for chat, text in bot.sent if chat == 10] == []
    assert any("588845" in text for chat, text in bot.sent if chat == 11)

    changed["lines"][0]["qty"] = 8
    again = RecordingBot()
    sent_again, failed_again = await post_match_records(again, [changed])
    assert sent_again == 0
    assert failed_again == set()
    assert again.sent == []


def _callbacks(bot: RecordingBot, chat_id: int) -> list[str]:
    found: list[str] = []
    for (chat, _text), markup in zip(bot.sent, bot.markups):
        if chat != chat_id or markup is None:
            continue
        found.append(markup.inline_keyboard[0][0].callback_data)
    return found


@pytest.mark.asyncio
async def test_posts_go_to_started_users_and_spare_admins(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "11,20")
    monkeypatch.setattr(intersection_feed, "SEND_GAP_SECONDS", 0)
    maker = await _prepare_memory_db()
    record = _record(
        useNDS=True,
        nds=20,
        ownerSrok="Постоплата не менее 60 дней",
        ownerSklad="Разовая закупка, апрель 2025.",
        confidence="high",
    )
    async with maker() as session:
        await users.register_start(session, UserStart(telegram_user_id=100, first_name="Анна"))
        await users.register_start(session, UserStart(telegram_user_id=200, first_name="Борис"))
        await users.register_start(session, UserStart(telegram_user_id=300, first_name="Вера"))
        await users.register_start(session, UserStart(telegram_user_id=400, first_name="Глеб"))
        await users.ban_user(session, 200)
        await users.mark_bot_blocked(session, 300, blocked=True)
        await users.ban_user(session, 20)
        await shown.mark_shown(
            session,
            telegram_chat_id=100,
            procedure_id=588845,
            content_hash="old",
            bucket="exact",
        )
        await session.commit()

    bot = RecordingBot()
    sent, failed = await post_match_records(bot, [record])
    assert sent == 2
    assert failed == set()
    assert bot.sent == [(11, format_match_card(record)), (400, format_match_card(record))]
    digest = content_hash(record)
    callback = match_card_keyboard(588845, digest).inline_keyboard[0][0].callback_data
    assert _callbacks(bot, 11) == [callback]
    assert _callbacks(bot, 400) == [callback]
    details_markup = match_card_keyboard(588845, digest, page=1, for_admin=True)
    assert [button.text for button in details_markup.inline_keyboard[0]] == ["Подходит", "Не подходит"]
    assert details_markup.inline_keyboard[0][0].callback_data.startswith("mf|588845|1|")
    assert details_markup.inline_keyboard[-1][0].text == "← К конкурсному листу"
    assert _notices(bot) == []


@pytest.mark.asyncio
async def test_card_failures_are_one_notice(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10")
    monkeypatch.setattr(intersection_feed, "SEND_GAP_SECONDS", 0)
    await _prepare_memory_db()

    class FailCards(RecordingBot):
        async def send_message(self, chat_id, text, reply_markup=None, **options):
            self.sent.append((int(chat_id), text))
            if text.startswith("⚠️"):
                return
            raise RuntimeError("card token=SECRET")

    bot = FailCards()
    sent, failed = await post_match_records(bot, [_record(), _record(procedure_id=3)])
    assert sent == 0
    assert failed == {588845, 3}
    notices = _notices(bot)
    assert len(notices) == 1
    assert "588845" in notices[0] and "3" in notices[0]
    _assert_notice_is_safe(notices[0])


@pytest.mark.asyncio
async def test_poll_without_new_procedures_stays_quiet(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10")

    def load(seen):
        return [], {1, 2, 3}

    def match(_procedures):
        raise AssertionError("classifier ran")

    saved = _patch_poll(monkeypatch, stored={1, 2, 3}, load=load, match=match)
    bot = RecordingBot()
    assert await poll_new_matches(bot) == 0
    assert bot.sent == []
    assert saved == [{1, 2, 3}]


@pytest.mark.asyncio
async def test_poll_with_no_intersections_stays_quiet(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10")

    def load(seen):
        return [{"id": 9}], {1, 9}

    def match(_procedures):
        return [], [], set()

    saved = _patch_poll(monkeypatch, stored={1}, load=load, match=match)
    bot = RecordingBot()
    assert await poll_new_matches(bot) == 0
    assert bot.sent == []
    assert saved == [{1, 9}]


@pytest.mark.asyncio
async def test_poll_failure_notice_skips_started_users(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10,20")
    maker = await _prepare_memory_db()
    async with maker() as session:
        await users.register_start(session, UserStart(telegram_user_id=100, first_name="Анна"))
        await session.commit()

    def load(_seen):
        raise RuntimeError("connection reset token=SECRET")

    _patch_poll(monkeypatch, stored={1, 2}, load=load)
    bot = RecordingBot()
    assert await poll_new_matches(bot) == 0
    assert [chat for chat, _text in bot.sent] == [10, 20]
    notice = bot.sent[0][1]
    assert notice.startswith("⚠️")
    assert "список конкурсных листов" in notice.lower()
    _assert_notice_is_safe(notice)


@pytest.mark.asyncio
async def test_poll_notifies_when_procedure_list_fails(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10,20")

    def load(_seen):
        raise RuntimeError("connection reset token=SECRET")

    saved = _patch_poll(monkeypatch, stored={1, 2}, load=load)
    bot = RecordingBot()
    assert await poll_new_matches(bot) == 0
    assert saved == []
    assert [chat for chat, _text in bot.sent] == [10, 20]
    assert len({text for _chat, text in bot.sent}) == 1
    notice = bot.sent[0][1]
    assert notice.startswith("⚠️")
    assert "список конкурсных листов" in notice.lower()
    _assert_notice_is_safe(notice)


@pytest.mark.asyncio
async def test_poll_notifies_when_procedure_page_is_truncated(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10")

    def load(_seen):
        raise RuntimeError("procedure list truncated at offset 200 of 900 key=sk-test-secret")

    _patch_poll(monkeypatch, stored={1}, load=load)
    bot = RecordingBot()
    assert await poll_new_matches(bot) == 0
    assert len(_notices(bot)) == 1
    notice = _notices(bot)[0]
    assert "неполной странице" in notice
    _assert_notice_is_safe(notice)


@pytest.mark.asyncio
async def test_poll_notifies_when_active_list_looks_truncated(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "15,16")

    def load(_seen):
        return [], set(range(100))

    def match(_procedures):
        raise AssertionError("classifier ran")

    saved = _patch_poll(monkeypatch, stored=set(range(500)), load=load, match=match)
    bot = RecordingBot()
    assert await poll_new_matches(bot) == 0
    assert saved == []
    assert [chat for chat, _text in bot.sent] == [15, 16]
    notice = bot.sent[0][1]
    assert "обрезан" in notice
    assert "сейчас 100" in notice
    assert "было 500" in notice
    assert notice == bot.sent[1][1]


@pytest.mark.asyncio
async def test_poll_notifies_when_matching_fails(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10")

    def load(_seen):
        return [{"id": 9}], {1, 9}

    def match(_procedures):
        raise _pipeline_error("OPENAI_API_KEY is missing sk-test-secret")

    saved = _patch_poll(monkeypatch, stored={1}, load=load, match=match)
    bot = RecordingBot()
    assert await poll_new_matches(bot) == 0
    assert saved == []
    notice = _notices(bot)[0]
    assert "сопоставить" in notice
    assert "9" in notice
    _assert_notice_is_safe(notice)


@pytest.mark.asyncio
async def test_poll_notifies_when_matching_exits(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10")

    def load(_seen):
        return [{"id": 4}], {1, 4}

    def match(_procedures):
        raise SystemExit("secret exit")

    _patch_poll(monkeypatch, stored={1}, load=load, match=match)
    bot = RecordingBot()
    assert await poll_new_matches(bot) == 0
    assert len(_notices(bot)) == 1
    assert "4" in _notices(bot)[0]
    _assert_notice_is_safe(_notices(bot)[0])


@pytest.mark.asyncio
async def test_poll_notifies_once_for_position_errors(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "15,16")

    def load(_seen):
        return [{"id": 4}, {"id": 5}, {"id": 6}], {1, 4, 5, 6}

    def match(_procedures):
        return [], [], {4, 5, 6}

    saved = _patch_poll(monkeypatch, stored={1}, load=load, match=match)
    bot = RecordingBot()
    assert await poll_new_matches(bot) == 0
    assert saved == [{1}]
    assert [chat for chat, _text in bot.sent] == [15, 16]
    assert len({text for _chat, text in bot.sent}) == 1
    notice = bot.sent[0][1]
    assert "4, 5, 6" in notice
    assert notice.startswith("⚠️")


@pytest.mark.asyncio
async def test_post_failure_stays_out_of_snapshot(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10")

    def load(_seen):
        return [{"id": 9}], {1, 9}

    def match(_procedures):
        return [_record(procedure_id=9)], [], set()

    async def post(_bot, records):
        assert [record["procedure_id"] for record in records] == [9]
        return 0, {9}

    saved = _patch_poll(monkeypatch, stored={1}, load=load, match=match)
    monkeypatch.setattr(intersection_feed, "post_match_records", post)
    bot = RecordingBot()
    assert await poll_new_matches(bot) == 0
    assert bot.sent == []
    assert saved == [{1}]


@pytest.mark.asyncio
async def test_poll_notifies_when_snapshot_is_unreadable(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10")

    def load(_seen):
        raise AssertionError("list was fetched")

    saved = _patch_poll(
        monkeypatch,
        stored=ValueError("garbage token=SECRET"),
        load=load,
    )
    bot = RecordingBot()
    assert await poll_new_matches(bot) == 0
    assert saved == []
    assert len(_notices(bot)) == 1
    notice = _notices(bot)[0]
    assert "не читается" in notice
    _assert_notice_is_safe(notice)


@pytest.mark.asyncio
async def test_match_poll_loop_notifies_on_unexpected_error(monkeypatch, matcher_runtime_db):
    monkeypatch.setenv("ADMIN_IDS", "42")
    monkeypatch.setattr(intersection_feed, "match_poll_interval_seconds", lambda: 0)
    calls = {"n": 0}

    async def poll(_bot, *, policy=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom token=SECRET")
        raise asyncio.CancelledError()

    monkeypatch.setattr(intersection_feed, "poll_new_matches", poll)
    bot = RecordingBot()
    with pytest.raises(asyncio.CancelledError):
        await match_poll_loop(bot)
    assert len(_notices(bot)) == 1
    assert "завершилась с ошибкой" in _notices(bot)[0]
    _assert_notice_is_safe(_notices(bot)[0])
    assert bot.sent[0][0] == 42


@pytest.mark.asyncio
async def test_match_poll_loop_stays_quiet_on_cancel(monkeypatch, matcher_runtime_db):
    monkeypatch.setattr(intersection_feed, "match_poll_interval_seconds", lambda: 0)

    async def poll(_bot, *, policy=None):
        raise asyncio.CancelledError()

    monkeypatch.setattr(intersection_feed, "poll_new_matches", poll)
    bot = RecordingBot()
    with pytest.raises(asyncio.CancelledError):
        await match_poll_loop(bot)
    assert bot.sent == []


@pytest.mark.asyncio
async def test_match_poll_loop_pauses_delivery_on_missing_policy_with_empty_history(monkeypatch, matcher_runtime_db):
    matcher_runtime_db.unlink()
    notices = []

    async def poll(_bot, *, policy=None):
        pytest.fail("ordinary feed must stay paused")

    async def notify(_bot, text):
        notices.append(text)
        raise asyncio.CancelledError()

    monkeypatch.setattr(intersection_feed, "poll_new_matches", poll)
    monkeypatch.setattr(intersection_feed, "notify_match_admins", notify)
    with pytest.raises(asyncio.CancelledError):
        await match_poll_loop(RecordingBot())
    assert len(notices) == 1 and "приостановлена" in notices[0]


@pytest.mark.asyncio
async def test_admin_notice_failure_is_not_retried(monkeypatch, caplog):
    monkeypatch.setenv("ADMIN_IDS", "1,2")

    class BadBot:
        def __init__(self):
            self.calls = 0

        async def send_message(self, chat_id, text, reply_markup=None, **options):
            self.calls += 1
            raise RuntimeError("blocked")

    bot = BadBot()
    with caplog.at_level(logging.ERROR, logger="jobs.intersection_feed"):
        await notify_match_admins(bot, "Не удалось получить список конкурсных листов.")
    assert bot.calls == 2
    assert caplog.text.count("admin notice failed") == 2

    monkeypatch.setenv("ADMIN_IDS", "nope")
    bot.calls = 0
    with caplog.at_level(logging.ERROR, logger="jobs.intersection_feed"):
        await notify_match_admins(bot, "Не удалось получить список конкурсных листов.")
    assert bot.calls == 0
    assert "ADMIN_IDS is unreadable" in caplog.text


@pytest.mark.asyncio
async def test_poll_classify_holds_the_catalog_lock(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10")
    seen = {}

    def load(_stored):
        return [{"id": 9}], {1, 9}

    def match(_procedures):
        seen["locked"] = intersection_feed.catalog_embed_lock.locked()
        return [], [], set()

    _patch_poll(monkeypatch, stored={1}, load=load, match=match)
    assert await poll_new_matches(RecordingBot()) == 0
    assert seen["locked"] is True
    assert intersection_feed.catalog_embed_lock.locked() is False


def test_stale_price_text_forwards_the_upload(monkeypatch):
    import matching.catalog as catalog

    captured = {}

    def warn(path, *, max_age_days, upload=None, today=None):
        captured["path"] = path
        captured["upload"] = upload
        captured["max_age_days"] = max_age_days
        return "note"

    monkeypatch.setattr(catalog, "find_price_xls", lambda: "/data/price-list.xls")
    monkeypatch.setattr(catalog, "stale_price_warning", warn)
    upload = {"path": "/data/price-list.xls", "original_name": "Прайс 26.04.2026.xls"}
    assert intersection_feed._stale_price_text(upload) == "note"
    assert captured["upload"] is upload
    assert captured["path"] == "/data/price-list.xls"
    assert captured["max_age_days"] > 0


@pytest.mark.asyncio
async def test_warn_stale_price_reads_price_upload(monkeypatch):
    from matching.catalog import PRICE_UPLOAD_KEY

    maker = get_session_maker()
    async with maker() as session:
        await kv.set_json(
            session,
            PRICE_UPLOAD_KEY,
            {"path": "/data/price-list.xls", "original_name": "26.04.2026.xls"},
        )
        await session.commit()
    seen = {}

    def fake(upload=None):
        seen["upload"] = upload
        return None

    monkeypatch.setattr(intersection_feed, "_stale_price_text", fake)
    await intersection_feed._warn_stale_price(RecordingBot())
    assert seen["upload"]["original_name"] == "26.04.2026.xls"


class _MissingPriceBot:
    def __init__(self):
        self.sent: list[tuple[int, str]] = []
        self.deleted: list[tuple[int, int]] = []
        self.fail_send: set[int] = set()
        self.fail_delete = False
        self._next = 100

    async def send_message(self, chat_id, text, reply_markup=None, **options):
        if int(chat_id) in self.fail_send:
            raise RuntimeError("blocked")
        self._next += 1
        self.sent.append((int(chat_id), text))
        return type("Sent", (), {"message_id": self._next})()

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((int(chat_id), int(message_id)))
        if self.fail_delete:
            raise RuntimeError("too old")


async def _missing_notice_rows():
    maker = get_session_maker()
    async with maker() as session:
        return await kv.get_json(session, intersection_feed.PRICE_MISSING_NOTICE_KEY)


@pytest.mark.asyncio
async def test_missing_price_notice_posts_once_and_deletes_when_the_file_returns(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10,20")

    def load(_seen):
        return [], {1}

    saved = _patch_poll(monkeypatch, stored={1}, load=load)

    def missing():
        raise FileNotFoundError("price")

    monkeypatch.setattr(intersection_feed, "_live_match_state", missing)
    bot = _MissingPriceBot()
    bot.fail_send = {20}
    assert await poll_new_matches(bot) == 0
    assert [chat for chat, text in bot.sent] == [10]
    assert "Не найден файл прайса" in bot.sent[0][1]
    assert await _missing_notice_rows() == [{"chat_id": 10, "message_id": 101}]

    bot.fail_send = set()
    assert await poll_new_matches(bot) == 0
    assert [chat for chat, _text in bot.sent] == [10, 20]
    assert await _missing_notice_rows() == [
        {"chat_id": 10, "message_id": 101},
        {"chat_id": 20, "message_id": 102},
    ]
    assert await poll_new_matches(bot) == 0
    assert len(bot.sent) == 2

    monkeypatch.setattr(intersection_feed, "_live_match_state", lambda: ("same", "same"))
    assert await poll_new_matches(bot) == 0
    assert bot.deleted == [(10, 101), (20, 102)]
    assert await _missing_notice_rows() is None
    assert saved == [{1}]

    monkeypatch.setattr(intersection_feed, "_live_match_state", missing)
    bot.sent.clear()
    bot.deleted.clear()
    assert await poll_new_matches(bot) == 0
    assert [chat for chat, _text in bot.sent] == [10, 20]
    assert await poll_new_matches(bot) == 0
    assert len(bot.sent) == 2

    monkeypatch.setattr(intersection_feed, "_live_match_state", lambda: ("same", "same"))
    bot.fail_delete = True
    assert await poll_new_matches(bot) == 0
    assert bot.deleted == [(10, 103), (20, 104)]
    assert await _missing_notice_rows() is None
    assert saved == [{1}, {1}]
