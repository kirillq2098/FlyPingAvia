"""Regression tests for clickable route suggestions without Telegram or live data."""
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message

from flypingavia.bot.handlers import AddWatch, create_router
from flypingavia.config import Settings
from flypingavia.services import locations
from flypingavia.services.locations import AirportInfo, LocationDirectory


@pytest.fixture
def directory(monkeypatch):
    directory = LocationDirectory()
    directory._loaded = True
    directory._cities_by_code = {
        "OVB": {"name": "Новосибирск", "has_flightable_airport": True},
        "MOW": {"name": "Москва", "has_flightable_airport": True},
        "MCX": {"name": "Махачкала", "has_flightable_airport": True},
        "NVS": {"name": "Новосибирская станция", "has_flightable_airport": False},
    }
    directory._airports_by_code = {
        code: AirportInfo(code, name, city)
        for code, name, city in [
            ("OVB", "Толмачёво", "OVB"),
            ("SVO", "Шереметьево", "MOW"),
            ("DME", "Домодедово", "MOW"),
            ("MCX", "Уйташ", "MCX"),
        ]
    }
    directory._airports_by_city = {
        city: [a for a in directory._airports_by_code.values() if a.city_code == city]
        for city in ("OVB", "MOW", "MCX")
    }
    directory._name_index = {
        "новосибирскаястанция": ["NVS"], "новосибирск": ["OVB"],
        "novosibirsk": ["OVB"], "москва": ["MOW"], "moscow": ["MOW"],
        "махачкала": ["MCX"], "makhachkala": ["MCX"],
        "шереметьево": ["SVO"], "домодедово": ["DME"],
        "мск": ["MOW"],
    }
    monkeypatch.setattr(locations, "_directory", directory)
    return directory


@pytest.mark.parametrize("query, code", [
    ("Но", "OVB"), ("Новос", "OVB"), ("Nov", "OVB"),
    ("Мах", "MCX"), ("Mos", "MOW"), ("Шере", "SVO"),
])
def test_partial_even_one_match_requires_choice(directory, query, code):
    exact, candidates = directory.resolve_for_selection(query)
    assert exact is None
    assert [p.code for p in candidates] == [code]


@pytest.mark.parametrize("query, code", [
    ("Новосибирск", "OVB"), ("MOW", "MOW"), ("мск", "MOW"),
    ("Moscow", "MOW"), ("SVO", "SVO"),
])
def test_exact_name_alias_and_iata_remain_direct(directory, query, code):
    exact, _ = directory.resolve_for_selection(query)
    assert exact.code == code


def test_city_preserves_all_airports_and_quote_resolver_unchanged(directory):
    _, candidates = directory.resolve_for_selection("Мо")
    assert candidates[0].search_codes == ("MOW", "SVO", "DME")
    assert directory.resolve_one("Мо") == (None, [])
    assert directory.resolve_for_selection("!") == (None, [])
    assert directory.resolve_for_selection("Яяя") == (None, [])


@pytest.fixture
async def flow(directory):
    settings = Settings(bot_token="1:T", app_env="test")
    router = create_router(settings, MagicMock(), MagicMock())
    handlers = {
        h.callback.__name__: h.callback
        for observer in (router.message, router.callback_query)
        for h in observer.handlers
    }
    storage = MemoryStorage()
    state = FSMContext(storage, StorageKey(bot_id=1, chat_id=1, user_id=1))
    await state.set_state(AddWatch.origin)
    message = MagicMock(spec=Message)
    message.answer = AsyncMock()
    yield handlers, state, message
    await storage.close()


def callback(message, data):
    return MagicMock(data=data, message=message, answer=AsyncMock())


def first_button(message):
    markup = message.answer.call_args.kwargs["reply_markup"]
    button = markup.inline_keyboard[0][0]
    assert len(button.callback_data.encode()) <= 64
    return button


async def test_origin_destination_click_and_stale_buttons(flow):
    handlers, state, message = flow
    message.text = "Новос"
    await handlers["add_origin"](message, state)
    origin_button = first_button(message)
    assert "Новосибирск" in origin_button.text
    assert await state.get_state() == AddWatch.origin.state

    # A new query invalidates the previous keyboard even at the same step.
    message.text = "Мо"
    await handlers["add_origin"](message, state)
    stale = callback(message, origin_button.callback_data)
    await handlers["pick_origin"](stale, state)
    stale.answer.assert_awaited_once()
    assert stale.answer.call_args.kwargs["show_alert"]
    assert await state.get_state() == AddWatch.origin.state

    message.text = "Новос"
    await handlers["add_origin"](message, state)
    origin_click = callback(message, first_button(message).callback_data)
    await handlers["pick_origin"](origin_click, state)
    assert await state.get_state() == AddWatch.destination.state
    assert (await state.get_data())["origin_code"] == "OVB"
    origin_click.answer.assert_awaited_once_with()

    message.text = "Мах"
    await handlers["add_destination"](message, state)
    dest_button = first_button(message)
    assert "Махачкала" in dest_button.text
    dest_click = callback(message, dest_button.callback_data)
    await handlers["pick_dest"](dest_click, state)
    assert await state.get_state() == AddWatch.depart_date.state
    data = await state.get_data()
    assert data["destination_code"] == "MCX"
    assert data["origin_code"] == "OVB"
    assert data["place_choice"] is None
    assert "Маршрут" in message.answer.call_args.args[0]

    duplicate = callback(message, dest_button.callback_data)
    await handlers["pick_dest"](duplicate, state)
    assert duplicate.answer.call_args.kwargs["show_alert"]
    assert await state.get_state() == AddWatch.depart_date.state


async def test_forged_code_and_cancelled_flow_do_not_change_state(flow):
    handlers, state, message = flow
    message.text = "Мо"
    await handlers["add_origin"](message, state)
    button = first_button(message)
    forged = callback(message, button.callback_data.rsplit(":", 1)[0] + ":MCX")
    await handlers["pick_origin"](forged, state)
    assert forged.answer.call_args.kwargs["show_alert"]
    await state.clear()
    old = callback(message, button.callback_data)
    await handlers["pick_origin"](old, state)
    assert old.answer.call_args.kwargs["show_alert"]
    assert await state.get_state() is None
    assert await state.get_data() == {}


async def test_manual_input_and_multiairport_selection(flow):
    handlers, state, message = flow
    message.text = "Мо"
    await handlers["add_origin"](message, state)
    button = first_button(message)
    assert "2 а/п" in button.text
    await handlers["pick_origin"](callback(message, button.callback_data), state)
    assert (await state.get_data())["origin_search"] == "MOW,SVO,DME"
    message.text = "MCX"
    await handlers["add_destination"](message, state)
    assert await state.get_state() == AddWatch.depart_date.state
    assert (await state.get_data())["destination_code"] == "MCX"


async def test_resolve_endpoint_returns_clickable_candidates(directory):
    from httpx import ASGITransport, AsyncClient
    from flypingavia.api.app import create_api

    settings = Settings(bot_token="1:T", app_env="test", webapp_dev_user_id=42)
    async with AsyncClient(transport=ASGITransport(app=create_api(settings)),
                           base_url="http://test") as client:
        response = await client.get("/api/resolve", params={"q": "Мо"})
    assert response.status_code == 200
    place = response.json()[0]
    assert place["code"] == "MOW"
    assert place["search_codes"] == ["MOW", "SVO", "DME"]


def test_miniapp_click_and_stale_response():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for executable Mini App regression")
    script = Path(__file__).with_name("place_selection_web.cjs")
    subprocess.run([node, str(script)], check=True, timeout=15)
