from __future__ import annotations

import logging
import re
from secrets import token_hex
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message

from flypingavia.bot import formatters as fmt
from flypingavia.bot import keyboards as kb
from flypingavia.config import Settings
from flypingavia.db import repository as repo
from flypingavia.db.models import Watch
from flypingavia.db.session import session_scope
from flypingavia.services.checker import PriceChecker
from flypingavia.services.locations import Place, get_location_directory, resolve_place, suggest_place
from flypingavia.services.prices import (
    PriceProvider,
    PriceQuote,
    align_band_to_quote,
    build_affiliate_url,
    build_price_provider,
)
from flypingavia.services.flexible_dates import search_flexible_trip, validate_flexibility_days
from flypingavia.services.threshold_policy import (
    band_from_snapshot,
    evaluate_low_threshold,
)

logger = logging.getLogger(__name__)


class AddWatch(StatesGroup):
    origin = State()
    destination = State()
    depart_date = State()
    trip_type = State()
    return_date = State()
    passengers = State()
    flexibility = State()
    custom_price = State()
    waiting_low_threshold_confirmation = State()


def _parse_date(value: str) -> date | None:
    raw = value.strip()
    for pattern in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y"):
        try:
            return datetime.strptime(raw, pattern).date()
        except ValueError:
            continue
    return None


def _parse_price(value: str) -> float | None:
    raw = (
        value.strip()
        .replace("\u00a0", "")
        .replace("\u202f", "")
        .replace(" ", "")
        .replace("₽", "")
        .replace("руб.", "")
        .replace("руб", "")
        .replace(",", ".")
    )
    if not raw:
        return None
    try:
        price = float(raw)
    except ValueError:
        return None
    if price <= 0:
        return None
    return price


def _place_payload(place: Place) -> dict:
    return {
        "code": place.code,
        "name": place.name,
        "kind": place.kind,
        "search": ",".join(place.search_codes),
        "airports": list(place.airport_codes),
    }


def _place_from_data(prefix: str, data: dict) -> Optional[Place]:
    code = data.get(f"{prefix}_code") or data.get(prefix)
    if not code:
        return None
    search = data.get(f"{prefix}_search") or code
    airports = tuple(c for c in str(search).split(",") if c)
    return Place(
        code=code,
        name=data.get(f"{prefix}_name") or code,
        kind=data.get(f"{prefix}_kind") or "city",
        airport_codes=airports if len(airports) > 1 or airports != (code,) else airports,
        airport_names=(),
    )


async def _ensure_user(message_or_user) -> None:
    user = message_or_user if hasattr(message_or_user, "id") else message_or_user.from_user
    async with session_scope() as session:
        await repo.get_or_create_user(session, telegram_id=user.id, username=user.username)


async def _ask_place_choice(
    message: Message,
    places: list[Place],
    state: FSMContext,
    *,
    prefix: str,
    title: str,
) -> None:
    token = token_hex(8)
    await state.update_data(place_choice={
        "prefix": prefix, "token": token, "codes": [p.code for p in places[:10]],
    })
    await message.answer(
        f"{title}\nВыберите вариант:",
        reply_markup=kb.places_kb(prefix, places, token=token),
    )


def _pax_from_data(data: dict) -> tuple[int, int, int]:
    return (
        max(1, int(data.get("adults") or 1)),
        max(0, int(data.get("children") or 0)),
        max(0, int(data.get("infants") or 0)),
    )


def _return_from_data(data: dict) -> Optional[date]:
    raw = data.get("return_date")
    return date.fromisoformat(raw) if raw else None


async def _fetch_quote_band(
    provider: PriceProvider,
    origin: Place,
    destination: Place,
    depart_date: Optional[date],
    currency: str,
    *,
    return_date: Optional[date] = None,
    adults: int = 1,
    children: int = 0,
    infants: int = 0,
):
    quote = await provider.get_trip_quote(
        origin.search_codes,
        destination.search_codes,
        depart_date=depart_date,
        return_date=return_date,
        adults=adults,
        children=children,
        infants=infants,
        currency=currency,
    )
    band = await provider.get_trip_band(
        origin.search_codes,
        destination.search_codes,
        depart_date=depart_date,
        return_date=return_date,
        adults=adults,
        children=children,
        infants=infants,
        currency=currency,
    )
    return quote, align_band_to_quote(band, quote)


def _airport_note(origin: Place, destination: Place) -> Optional[str]:
    notes = []
    if origin.kind == "city" and len(origin.airport_codes) > 1:
        notes.append(f"Аэропорты вылета: {', '.join(origin.airport_codes)} — беру самый дешёвый")
    if destination.kind == "city" and len(destination.airport_codes) > 1:
        notes.append(f"Аэропорты прилёта: {', '.join(destination.airport_codes)} — беру самый дешёвый")
    return "\n".join(notes) if notes else None


async def _ask_trip_type(message: Message, state: FSMContext, depart_date: Optional[date]) -> None:
    await state.update_data(depart_date=depart_date.isoformat() if depart_date else None)
    await state.set_state(AddWatch.trip_type)
    await message.answer(
        "Тип билета:",
        reply_markup=kb.trip_type_kb(),
    )


async def _continue_to_preview(message: Message, state: FSMContext, settings: Settings, provider: PriceProvider) -> None:
    """Пассажиров пока не спрашиваем — всегда 1 взрослый (нет Flight Search API)."""
    await state.update_data(adults=1, children=0, infants=0)
    data = await state.get_data()
    origin = _place_from_data("origin", data)
    destination = _place_from_data("destination", data)
    if not origin or not destination:
        await message.answer("Сессия истекла. Нажмите ➕ Создать подписку")
        await state.clear()
        return
    depart_date = date.fromisoformat(data["depart_date"]) if data.get("depart_date") else None
    return_date = _return_from_data(data)

    # CS-07: спросить гибкость, если есть конкретная дата и значение ещё не выбрано.
    if depart_date is not None and data.get("flexibility_days") is None:
        await state.set_state(AddWatch.flexibility)
        await message.answer(
            "Насколько дата может измениться?",
            reply_markup=kb.flexibility_kb(),
        )
        return

    if data.get("flexibility_days") is None:
        await state.update_data(flexibility_days=0)

    await _show_route_preview(
        message,
        settings,
        provider,
        state,
        origin,
        destination,
        depart_date,
        return_date=return_date,
        adults=1,
        children=0,
        infants=0,
    )


async def _show_route_preview(
    message: Message,
    settings: Settings,
    provider: PriceProvider,
    state: FSMContext,
    origin: Place,
    destination: Place,
    depart_date: Optional[date],
    *,
    return_date: Optional[date] = None,
    adults: int = 1,
    children: int = 0,
    infants: int = 0,
) -> None:
    data = await state.get_data()
    try:
        flex = validate_flexibility_days(data.get("flexibility_days", 0))
    except ValueError:
        flex = 0
        await state.update_data(flexibility_days=0)

    wait = await message.answer(
        "Ищу по аэропортам и формирую ориентир по стоимости…",
        reply_markup=kb.cancel_kb(),
    )
    quote = None
    band = None
    found_depart = depart_date
    found_return = return_date
    offset_days = 0
    try:
        result = await search_flexible_trip(
            provider,
            origins=origin.search_codes,
            destinations=destination.search_codes,
            depart_date=depart_date,
            return_date=return_date,
            flexibility_days=flex,
            adults=adults,
            children=children,
            infants=infants,
            currency=settings.currency,
        )
        if result is not None:
            quote = result.quote
            band = result.band
            found_depart = result.found_depart_date
            found_return = result.found_return_date
            offset_days = result.offset_days
    except Exception:
        quote, band = await _fetch_quote_band(
            provider,
            origin,
            destination,
            depart_date,
            settings.currency,
            return_date=return_date,
            adults=adults,
            children=children,
            infants=infants,
        )

    draft_id = (
        f"{origin.code}{destination.code}"
        f"{depart_date.isoformat() if depart_date else 'any'}"
        f"{return_date.isoformat() if return_date else 'ow'}"
        f"a{adults}c{children}i{infants}f{flex}"
    )
    await state.update_data(
        origin_code=origin.code,
        origin_name=origin.name,
        origin_kind=origin.kind,
        origin_search=",".join(origin.search_codes),
        destination_code=destination.code,
        destination_name=destination.name,
        destination_kind=destination.kind,
        destination_search=",".join(destination.search_codes),
        depart_date=depart_date.isoformat() if depart_date else None,
        return_date=return_date.isoformat() if return_date else None,
        adults=adults,
        children=children,
        infants=infants,
        flexibility_days=flex,
        draft_id=draft_id,
        band_cheap_max=float(band.cheap_max) if band else None,
        band_typical=float(band.typical) if band else None,
        band_expensive_min=float(band.expensive_min) if band else None,
        band_sample_size=int(band.sample_size) if band else None,
        pending_threshold=None,
    )

    text = fmt.format_price_card(
        origin=origin.code,
        destination=destination.code,
        depart_date=found_depart if found_depart is not None else depart_date,
        quote=quote,
        band=band,
        title="📊 Выберите порог",
        origin_name=origin.name,
        destination_name=destination.name,
        airport_note=_airport_note(origin, destination),
        return_date=found_return if found_return is not None else return_date,
        adults=adults,
        children=children,
        infants=infants,
        found_depart_date=found_depart,
        found_return_date=found_return,
        offset_days=offset_days,
        primary_depart_date=depart_date,
        primary_return_date=return_date,
        flexibility_days=flex,
    )
    text += "\n\n" + fmt.format_flexibility_summary(
        depart_date=depart_date,
        return_date=return_date,
        flexibility_days=flex,
    )
    text += "\n\nВыберите порог кнопкой или введите свою сумму."

    markup = kb.threshold_kb(draft_id, int(band.cheap_max), int(band.typical)) if band else None
    try:
        await wait.edit_text(text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
    except Exception:
        await message.answer(text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)

    if band is None:
        await state.set_state(AddWatch.custom_price)
        await message.answer(
            "Не удалось рассчитать ориентир по стоимости. Введите порог числом, например <code>12000</code>",
            parse_mode="HTML",
            reply_markup=kb.cancel_kb(),
        )


async def _create_watch_from_state(
    *,
    telegram_id: int,
    username: Optional[str],
    settings: Settings,
    data: dict,
    max_price: float,
) -> int:
    depart_date = date.fromisoformat(data["depart_date"]) if data.get("depart_date") else None
    return_date = _return_from_data(data)
    adults, children, infants = _pax_from_data(data)
    async with session_scope() as session:
        user = await repo.get_or_create_user(session, telegram_id=telegram_id, username=username)
        watch = await repo.add_watch(
            session,
            user=user,
            origin=data["origin_code"],
            destination=data["destination_code"],
            origin_name=data.get("origin_name"),
            destination_name=data.get("destination_name"),
            origin_search=data.get("origin_search"),
            destination_search=data.get("destination_search"),
            max_price=max_price,
            depart_date=depart_date,
            return_date=return_date,
            adults=adults,
            children=children,
            infants=infants,
            currency=settings.currency,
            flexibility_days=int(data.get("flexibility_days") or 0),
        )
        return watch.id


def _band_from_state_data(data: dict):
    return band_from_snapshot(
        cheap_max=data.get("band_cheap_max"),
        typical=data.get("band_typical"),
        expensive_min=data.get("band_expensive_min"),
        sample_size=data.get("band_sample_size"),
        currency=str(data.get("currency") or "RUB"),
    )


async def _finalize_watch_creation(
    *,
    target: Message,
    telegram_id: int,
    username: Optional[str],
    settings: Settings,
    provider: PriceProvider,
    state: FSMContext,
    data: dict,
    max_price: float,
) -> int:
    """Создать Watch ровно один раз и показать карточку успеха."""
    watch_id = await _create_watch_from_state(
        telegram_id=telegram_id,
        username=username,
        settings=settings,
        data=data,
        max_price=max_price,
    )
    await state.clear()
    await _confirm_watch_message(target, settings, provider, data, watch_id, max_price)
    try:
        from flypingavia.services.beta_hooks import maybe_schedule_survey_a_for_user

        async with session_scope() as session:
            user = await repo.get_or_create_user(
                session, telegram_id=telegram_id, username=username
            )
            user_pk = user.id
        await maybe_schedule_survey_a_for_user(user_id=user_pk, settings=settings)
    except Exception:
        logger.exception("beta survey schedule skipped after watch create")
    return watch_id


async def _finalize_after_low_threshold_confirm(
    *,
    target: Message,
    telegram_id: int,
    username: Optional[str],
    settings: Settings,
    provider: PriceProvider,
    state: FSMContext,
    data: dict,
    pending: float,
) -> int | None:
    """Снять pending (анти-дубль), создать Watch; при ошибке вернуть pending."""
    await state.update_data(pending_threshold=None)
    try:
        return await _finalize_watch_creation(
            target=target,
            telegram_id=telegram_id,
            username=username,
            settings=settings,
            provider=provider,
            state=state,
            data=data,
            max_price=float(pending),
        )
    except Exception:
        await state.update_data(pending_threshold=float(pending))
        await state.set_state(AddWatch.waiting_low_threshold_confirmation)
        logger.exception(
            "Failed to create Watch after low-threshold confirmation user=%s",
            telegram_id,
        )
        await target.answer(
            "Не удалось сохранить подписку. Попробуйте ещё раз.",
            reply_markup=kb.low_threshold_confirm_kb(),
        )
        return None


async def _offer_or_create_watch(
    *,
    target: Message,
    telegram_id: int,
    username: Optional[str],
    settings: Settings,
    provider: PriceProvider,
    state: FSMContext,
    data: dict,
    max_price: float,
) -> int | None:
    """CS-05: предупредить при низком пороге либо сразу создать Watch."""
    band = _band_from_state_data(data)
    decision = evaluate_low_threshold(max_price, band, currency=settings.currency)
    if decision.warn and decision.cheap_max is not None:
        await state.update_data(pending_threshold=float(max_price))
        await state.set_state(AddWatch.waiting_low_threshold_confirmation)
        await target.answer(
            fmt.format_low_threshold_warning(
                max_price,
                decision.cheap_max,
                decision.currency,
            ),
            parse_mode="HTML",
            reply_markup=kb.low_threshold_confirm_kb(),
        )
        return None
    return await _finalize_watch_creation(
        target=target,
        telegram_id=telegram_id,
        username=username,
        settings=settings,
        provider=provider,
        state=state,
        data=data,
        max_price=max_price,
    )


async def _confirm_watch_message(
    target: Message,
    settings: Settings,
    provider: PriceProvider,
    data: dict,
    watch_id: int,
    max_price: float,
) -> None:
    origin = _place_from_data("origin", data)
    destination = _place_from_data("destination", data)
    assert origin and destination
    depart_date = date.fromisoformat(data["depart_date"]) if data.get("depart_date") else None
    return_date = _return_from_data(data)
    adults, children, infants = _pax_from_data(data)
    quote, band = await _fetch_quote_band(
        provider,
        origin,
        destination,
        depart_date,
        settings.currency,
        return_date=return_date,
        adults=adults,
        children=children,
        infants=infants,
    )
    link = build_affiliate_url(
        origin.code,
        destination.code,
        settings.affiliate_marker,
        depart_date,
        return_date=return_date,
        adults=adults,
        children=children,
        infants=infants,
    )
    text = fmt.format_price_card(
        origin=origin.code,
        destination=destination.code,
        depart_date=depart_date,
        quote=quote,
        band=band,
        threshold=max_price,
        title="✅ Подписка создана",
        watch_id=watch_id,
        origin_name=origin.name,
        destination_name=destination.name,
        airport_note=_airport_note(origin, destination),
        return_date=return_date,
        adults=adults,
        children=children,
        infants=infants,
        checked_at=None,
        display_timezone=settings.display_tz,
    )
    await target.answer(
        text,
        parse_mode="HTML",
        reply_markup=kb.after_watch_kb(watch_id, link),
        disable_web_page_preview=True,
    )
    await target.answer("Главное меню:", reply_markup=kb.main_menu(settings.telegram_webapp_url))


def create_router(settings: Settings, checker: PriceChecker, provider: PriceProvider) -> Router:
    router = Router(name="main")
    webapp = settings.telegram_webapp_url

    def menu():
        return kb.main_menu(webapp)

    @router.message(CommandStart())
    async def cmd_start(message: Message, state: FSMContext, command: CommandObject) -> None:
        await state.clear()
        from datetime import timedelta

        from flypingavia.bot.share_tokens import (
            INVALID_SHARE_MESSAGE,
            attribution_source_for_start_payload,
            create_share_callback_proof,
            parse_share_payload,
        )
        from flypingavia.bot.start_payload import normalize_start_payload

        source = normalize_start_payload(command.args if command else None)
        attribution_source = attribution_source_for_start_payload(source)
        user = message.from_user
        if user is None:
            return
        now = datetime.now(timezone.utc)
        share_id = None
        share_snapshot = None
        confirm_proof = None
        async with session_scope() as session:
            await repo.record_user_start(
                session,
                telegram_user_id=user.id,
                source=attribution_source,
                started_at=now,
                username=user.username,
            )
            raw_share = parse_share_payload(source)
            if raw_share:
                share_row = await repo.get_valid_watch_share(
                    session, raw_token=raw_share, now=now
                )
                if share_row is not None and share_row.watch is not None:
                    share_id = share_row.id
                    w = share_row.watch
                    share_snapshot = {
                        "origin": w.origin,
                        "destination": w.destination,
                        "origin_name": w.origin_name,
                        "destination_name": w.destination_name,
                        "depart_date": w.depart_date,
                        "return_date": w.return_date,
                        "adults": w.adults,
                        "children": w.children,
                        "infants": w.infants,
                        "max_price": w.max_price,
                        "currency": w.currency,
                        "flexibility_days": int(getattr(w, "flexibility_days", 0) or 0),
                    }
                    confirm_proof = create_share_callback_proof(
                        share_id=share_id,
                        telegram_user_id=user.id,
                        expires_at=now
                        + timedelta(seconds=settings.watch_share_callback_ttl_seconds),
                        secret=settings.watch_share_callback_secret,
                    )
        if attribution_source:
            logging.getLogger("flypingavia.bot").debug("Telegram start source recorded")

        await get_location_directory().ensure_loaded()

        # TG-04: валидный share → preview вместо полного welcome
        if source and parse_share_payload(source):
            if share_id is not None and share_snapshot is not None and confirm_proof:
                preview = fmt.format_shared_watch_preview(
                    type("W", (), share_snapshot)()
                )
                await message.answer(
                    preview,
                    parse_mode="HTML",
                    reply_markup=kb.share_confirm_kb(confirm_proof),
                )
                await message.answer("Главное меню:", reply_markup=menu())
                return
            await message.answer(INVALID_SHARE_MESSAGE)
            # fall through to normal welcome

        # Closed Beta Phase A: cohort + one-shot onboarding
        beta_onboarding_pending = False
        if settings.beta_enabled and source:
            from flypingavia.bot.beta_codes import (
                is_allowed_beta_code,
                parse_beta_invite_code,
            )
            from flypingavia.services import beta_repo as beta_repo

            invite_code = parse_beta_invite_code(source)
            if is_allowed_beta_code(
                invite_code, allowed=settings.beta_invite_code_set
            ):
                async with session_scope() as session:
                    db_user = await repo.get_or_create_user(
                        session, telegram_id=user.id, username=user.username
                    )
                    part, _created = await beta_repo.upsert_participant(
                        session,
                        user_id=db_user.id,
                        cohort_code=str(invite_code),
                        now=now,
                    )
                    if part.onboarding_sent_at is None:
                        beta_onboarding_pending = True
                        await beta_repo.mark_onboarding_sent(
                            session, user_id=db_user.id, now=now
                        )

        # BUG-03B/C: welcome with Inline WebAppInfo CTA (open_app_kb).
        # Reply Keyboard has no WebApp row; sync it with a short follow-up so iOS
        # shows the persistent actions keyboard (not only the keyboard icon).
        if webapp:
            start_text = (
                f"{fmt.format_start_message(user.first_name)}\n\n"
                f"{fmt.mini_app_text('')}"
            )
            if beta_onboarding_pending:
                start_text = f"{start_text}\n\n{fmt.format_beta_onboarding_extra()}"
                start_markup = kb.open_app_kb(webapp)
            else:
                start_markup = kb.open_app_kb(webapp)
            button_type = "inline_keyboard_web_app"
        else:
            start_text = (
                f"{fmt.format_start_message(user.first_name)}\n\n"
                f"{fmt.mini_app_unavailable_text()}"
            )
            if beta_onboarding_pending:
                start_text = f"{start_text}\n\n{fmt.format_beta_onboarding_extra()}"
            start_markup = menu()
            button_type = "none"
        await message.answer(
            start_text,
            parse_mode="HTML",
            reply_markup=start_markup,
        )
        if beta_onboarding_pending:
            await message.answer(
                "Подтвердите участие в бете:",
                reply_markup=kb.beta_consent_kb(),
            )
        if webapp:
            await message.answer("Главное меню:", reply_markup=menu())
        try:
            from flypingavia.diagnostics.miniapp_session import (
                mask_chat_id,
                utc_now_iso,
                write_diag_event,
            )
            from flypingavia.bot.menu_button import telegram_webapp_button_url

            web_url = telegram_webapp_button_url(webapp) if webapp else ""
            write_diag_event(
                {
                    "kind": "bot",
                    "event": "bot_start_received",
                    "stage": "bot_start_received",
                    "ts": utc_now_iso(),
                    "bot_username": "FlyPingAvia_Bot",
                    "bot_id": 8855806512,
                    "chat_id_masked": mask_chat_id(message.chat.id if message.chat else None),
                    "message_id": int(message.message_id or 0),
                    "button_type": button_type,
                    "button_url": web_url[:128],
                    "polling": True,
                    "detail": "menu_button_press_not_delivered_to_bot",
                }
            )
        except Exception:
            logging.getLogger("flypingavia.bot").debug("diag start log skipped", exc_info=True)

    @router.message(Command("help"))
    @router.message(F.text == kb.BTN_HELP)
    async def cmd_help(message: Message) -> None:
        await message.answer(fmt.format_help_message(), parse_mode="HTML", reply_markup=menu())

    @router.message(Command("admin_health"))
    async def cmd_admin_health(message: Message) -> None:
        user = message.from_user
        if user is None or user.id not in settings.admin_user_id_set:
            return
        from sqlalchemy import func, select, text

        from flypingavia.db.models import Watch
        from flypingavia.monitoring.formatters import format_admin_health_status
        from flypingavia.monitoring.health_alerts import count_open_incidents
        from flypingavia.monitoring.heartbeat import get_runtime_state
        from flypingavia.monitoring.keys import COMPONENT_PRICE_CHECKER

        db_ok = True
        open_n = 0
        last_success = None
        checker_ok = True
        try:
            async with session_scope() as session:
                await session.execute(text("SELECT 1"))
                open_n = await count_open_incidents(session)
                state = await get_runtime_state(
                    session, component_key=COMPONENT_PRICE_CHECKER
                )
                if state is not None:
                    last_success = state.last_success_at
                    stale = settings.effective_checker_stale_after_seconds
                    if state.last_completed_at is not None:
                        from flypingavia.monitoring.health_alerts import _aware

                        age = (
                            datetime.now(timezone.utc) - _aware(state.last_completed_at)
                        ).total_seconds()
                        checker_ok = age < stale
                active = int(
                    (
                        await session.execute(
                            select(func.count())
                            .select_from(Watch)
                            .where(Watch.is_active.is_(True))
                        )
                    ).scalar_one()
                    or 0
                )
                if active == 0:
                    checker_ok = True
        except Exception:
            db_ok = False
            checker_ok = False

        webapp_ok: bool | None = None
        if settings.is_production:
            webapp_ok = bool(settings.webapp_url and settings.webapp_https)
        text = format_admin_health_status(
            db_ok=db_ok,
            checker_ok=checker_ok,
            provider_ok=not settings.is_demo_prices,
            webapp_ok=webapp_ok,
            open_incidents=open_n,
            last_success_at=last_success,
            display_timezone=settings.display_tz,
        )
        await message.answer(text, parse_mode="HTML", reply_markup=menu())

    @router.message(Command("cancel"))
    @router.message(F.text == "❌ Отмена")
    async def cmd_cancel(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("Отменил. Можно начать снова.", reply_markup=menu())

    @router.message(Command("add"))
    @router.message(F.text == kb.BTN_CREATE_WATCH)
    @router.callback_query(F.data == "menu:add")
    async def start_add(event: Message | CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await state.set_state(AddWatch.origin)
        await get_location_directory().ensure_loaded()
        text = fmt.format_add_watch_intro()
        if isinstance(event, CallbackQuery):
            await event.answer()
            await event.message.answer(text, parse_mode="HTML", reply_markup=kb.cancel_kb())
        else:
            await event.answer(text, parse_mode="HTML", reply_markup=kb.cancel_kb())

    async def _set_origin_and_ask_dest(message: Message, state: FSMContext, place: Place) -> None:
        payload = _place_payload(place)
        await state.update_data(
            origin_code=payload["code"],
            origin_name=payload["name"],
            origin_kind=payload["kind"],
            origin_search=payload["search"],
        )
        await state.set_state(AddWatch.destination)
        extra = ""
        if place.kind == "city" and len(place.airport_codes) > 1:
            extra = f"\nАэропорты: {', '.join(place.airport_codes)} — выберу самый дешёвый"
        await message.answer(
            f"Откуда: <b>{place.short_label}</b>{extra}\n\n"
            "Куда летим? Город или код, например <code>Анталья</code> / <code>AYT</code>",
            parse_mode="HTML",
            reply_markup=kb.cancel_kb(),
        )

    async def _set_dest_and_ask_date(message: Message, state: FSMContext, place: Place) -> None:
        payload = _place_payload(place)
        await state.update_data(
            destination_code=payload["code"],
            destination_name=payload["name"],
            destination_kind=payload["kind"],
            destination_search=payload["search"],
        )
        await state.set_state(AddWatch.depart_date)
        data = await state.get_data()
        extra = ""
        if place.kind == "city" and len(place.airport_codes) > 1:
            extra = f"\nАэропорты прилёта: {', '.join(place.airport_codes)}"
        await message.answer(
            f"Маршрут <b>{data.get('origin_name')} ({data.get('origin_code')}) → {place.short_label}</b>"
            f"{extra}\n\n"
            "Введите дату вылета (<code>10.09.2026</code>) или нажмите «Любая дата».",
            parse_mode="HTML",
            reply_markup=kb.skip_date_kb(),
        )

    @router.callback_query(F.data.startswith("quick:"))
    async def quick_route(callback: CallbackQuery, state: FSMContext) -> None:
        _, origin_code, destination_code = callback.data.split(":")
        await get_location_directory().ensure_loaded()
        directory = get_location_directory()
        origin = directory.resolve_one(origin_code)[0]
        destination = directory.resolve_one(destination_code)[0]
        if not origin or not destination:
            await callback.answer("Не удалось распознать маршрут", show_alert=True)
            return
        await state.clear()
        await state.update_data(
            origin_code=origin.code,
            origin_name=origin.name,
            origin_kind=origin.kind,
            origin_search=",".join(origin.search_codes),
            destination_code=destination.code,
            destination_name=destination.name,
            destination_kind=destination.kind,
            destination_search=",".join(destination.search_codes),
        )
        await state.set_state(AddWatch.depart_date)
        await callback.answer()
        await callback.message.answer(
            f"Маршрут <b>{origin.short_label} → {destination.short_label}</b>\n"
            "Введите дату или нажмите «Любая дата».",
            parse_mode="HTML",
            reply_markup=kb.skip_date_kb(),
        )

    async def _pick_place(callback: CallbackQuery, state: FSMContext, prefix: str,
                          expected_state: State) -> Optional[Place]:
        parts = (callback.data or "").split(":")
        data = await state.get_data()
        choice = data.get("place_choice") or {}
        if (
            len(parts) != 3 or parts[0] != prefix
            or await state.get_state() != expected_state.state
            or choice.get("prefix") != prefix
            or choice.get("token") != parts[1]
            or parts[2] not in choice.get("codes", [])
            or (prefix == "pick_dest" and not data.get("origin_code"))
            or not isinstance(callback.message, Message)
        ):
            await callback.answer("Подсказка устарела. Введите город заново.", show_alert=True)
            return None
        place = get_location_directory().resolve_one(parts[2])[0]
        if not place:
            await callback.answer("Город не найден. Введите его заново.", show_alert=True)
            return None
        # Consume this prompt before any network call so a second tap cannot reuse it.
        await state.update_data(place_choice=None)
        return place

    @router.callback_query(F.data.startswith("pick_origin:"))
    async def pick_origin(callback: CallbackQuery, state: FSMContext) -> None:
        place = await _pick_place(callback, state, "pick_origin", AddWatch.origin)
        if place:
            await _set_origin_and_ask_dest(callback.message, state, place)
            await callback.answer()

    @router.callback_query(F.data.startswith("pick_dest:"))
    async def pick_dest(callback: CallbackQuery, state: FSMContext) -> None:
        place = await _pick_place(callback, state, "pick_dest", AddWatch.destination)
        if place:
            await _set_dest_and_ask_date(callback.message, state, place)
            await callback.answer()

    @router.message(AddWatch.origin)
    async def add_origin(message: Message, state: FSMContext) -> None:
        await state.update_data(place_choice=None)
        place, candidates = await suggest_place(message.text or "")
        if place:
            await _set_origin_and_ask_dest(message, state, place)
            return
        if candidates:
            await _ask_place_choice(
                message, candidates, state, prefix="pick_origin", title="Выберите город вылета."
            )
            return
        await message.answer(
            "Не распознал город. Введите хотя бы 2 буквы, название или код <code>MOW</code>.",
            parse_mode="HTML",
        )

    @router.message(AddWatch.destination)
    async def add_destination(message: Message, state: FSMContext) -> None:
        await state.update_data(place_choice=None)
        place, candidates = await suggest_place(message.text or "")
        if place:
            await _set_dest_and_ask_date(message, state, place)
            return
        if candidates:
            await _ask_place_choice(
                message, candidates, state, prefix="pick_dest", title="Выберите город прилёта."
            )
            return
        await message.answer(
            "Не распознал город. Введите хотя бы 2 буквы, название или код <code>AYT</code>.",
            parse_mode="HTML",
        )

    @router.message(AddWatch.depart_date, F.text == "📅 Любая дата")
    async def add_any_date(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        if not data.get("origin_code") or not data.get("destination_code"):
            await message.answer("Сессия истекла. Нажмите ➕ Создать подписку", reply_markup=menu())
            await state.clear()
            return
        await _ask_trip_type(message, state, None)

    @router.message(AddWatch.depart_date)
    async def add_date(message: Message, state: FSMContext) -> None:
        depart_date = _parse_date(message.text or "")
        if depart_date is None:
            await message.answer(
                "Дата в формате <code>2026-09-10</code> или <code>10.09.2026</code>",
                parse_mode="HTML",
            )
            return
        data = await state.get_data()
        if not data.get("origin_code") or not data.get("destination_code"):
            await message.answer("Сессия истекла. Нажмите ➕ Создать подписку", reply_markup=menu())
            await state.clear()
            return
        await _ask_trip_type(message, state, depart_date)

    @router.callback_query(AddWatch.trip_type, F.data.startswith("trip:"))
    async def choose_trip_type(callback: CallbackQuery, state: FSMContext) -> None:
        kind = callback.data.split(":")[1]
        await callback.answer()
        data = await state.get_data()
        if not data.get("origin_code"):
            await callback.message.answer("Сессия истекла. Нажмите ➕ Создать подписку", reply_markup=menu())
            await state.clear()
            return

        if kind == "round":
            await state.update_data(return_date=None)
            await state.set_state(AddWatch.return_date)
            depart_raw = data.get("depart_date")
            hint = ""
            if depart_raw:
                hint = f"\nДата вылета: <b>{depart_raw}</b>"
            await callback.message.answer(
                f"Дата обратного вылета?{hint}\n"
                "Формат <code>20.09.2026</code> или нажмите «Обратно +7 дней».",
                parse_mode="HTML",
                reply_markup=kb.skip_return_kb(),
            )
            return

        await state.update_data(return_date=None)
        await _continue_to_preview(callback.message, state, settings, provider)

    @router.message(AddWatch.return_date, F.text == "📅 Обратно +7 дней")
    async def add_return_plus7(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        depart_raw = data.get("depart_date")
        if depart_raw:
            return_date = date.fromisoformat(depart_raw) + timedelta(days=7)
        else:
            return_date = date.today() + timedelta(days=14)
        await state.update_data(return_date=return_date.isoformat())
        await _continue_to_preview(message, state, settings, provider)

    @router.message(AddWatch.return_date)
    async def add_return_date(message: Message, state: FSMContext) -> None:
        return_date = _parse_date(message.text or "")
        if return_date is None:
            await message.answer(
                "Дата в формате <code>2026-09-20</code> или <code>20.09.2026</code>",
                parse_mode="HTML",
            )
            return
        data = await state.get_data()
        depart_raw = data.get("depart_date")
        if depart_raw:
            depart_date = date.fromisoformat(depart_raw)
            if return_date < depart_date:
                await message.answer("Дата возврата не может быть раньше вылета.")
                return
        await state.update_data(return_date=return_date.isoformat())
        await _continue_to_preview(message, state, settings, provider)

    @router.callback_query(AddWatch.passengers, F.data.startswith("pax:"))
    async def choose_passengers(callback: CallbackQuery, state: FSMContext) -> None:
        # Старые сообщения с кнопками пассажиров — сразу к превью (1 взр.)
        await callback.answer()
        await _continue_to_preview(callback.message, state, settings, provider)

    @router.callback_query(AddWatch.flexibility, F.data.startswith("flex:"))
    async def choose_flexibility(callback: CallbackQuery, state: FSMContext) -> None:
        raw = (callback.data or "").split(":")[-1]
        try:
            flex = validate_flexibility_days(int(raw))
        except (ValueError, TypeError):
            await callback.answer("Некорректная гибкость", show_alert=True)
            return
        await state.update_data(flexibility_days=flex)
        await callback.answer()
        data = await state.get_data()
        depart_date = date.fromisoformat(data["depart_date"]) if data.get("depart_date") else None
        return_date = _return_from_data(data)
        summary = fmt.format_flexibility_summary(
            depart_date=depart_date,
            return_date=return_date,
            flexibility_days=flex,
        )
        await callback.message.answer(summary)
        await _continue_to_preview(callback.message, state, settings, provider)

    @router.callback_query(F.data.startswith("thr:"))
    async def choose_threshold(callback: CallbackQuery, state: FSMContext) -> None:
        parts = callback.data.split(":")
        if len(parts) < 4:
            await callback.answer("Ошибка кнопки", show_alert=True)
            return
        _, _draft_id, kind, price_raw = parts
        data = await state.get_data()
        if not data.get("origin_code"):
            await callback.answer("Сессия истекла — нажмите ➕ Создать подписку", show_alert=True)
            return

        if kind == "custom":
            await state.set_state(AddWatch.custom_price)
            await callback.answer()
            await callback.message.answer(
                "Введите свою цену-порог числом, например <code>32000</code>",
                parse_mode="HTML",
                reply_markup=kb.cancel_kb(),
            )
            return

        max_price = float(price_raw)
        await callback.answer()
        await _offer_or_create_watch(
            target=callback.message,
            telegram_id=callback.from_user.id,
            username=callback.from_user.username,
            settings=settings,
            provider=provider,
            state=state,
            data=data,
            max_price=max_price,
        )

    @router.message(AddWatch.custom_price)
    async def add_custom_price(message: Message, state: FSMContext) -> None:
        max_price = _parse_price(message.text or "")
        if max_price is None:
            await message.answer(
                "Введите положительное число, например <code>12000</code> или <code>12 000</code>.",
                parse_mode="HTML",
            )
            return
        data = await state.get_data()
        if not data.get("origin_code"):
            await state.clear()
            await message.answer("Сессия истекла. Нажмите ➕ Создать подписку", reply_markup=menu())
            return
        await _offer_or_create_watch(
            target=message,
            telegram_id=message.from_user.id,
            username=message.from_user.username,
            settings=settings,
            provider=provider,
            state=state,
            data=data,
            max_price=max_price,
        )

    @router.callback_query(
        AddWatch.waiting_low_threshold_confirmation,
        F.data == "lowthr:save",
    )
    async def confirm_low_threshold(callback: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        pending = data.get("pending_threshold")
        if pending is None or not data.get("origin_code"):
            await callback.answer("Уже сохранено или сессия истекла", show_alert=True)
            return
        await callback.answer("Сохраняю…")
        await _finalize_after_low_threshold_confirm(
            target=callback.message,
            telegram_id=callback.from_user.id,
            username=callback.from_user.username,
            settings=settings,
            provider=provider,
            state=state,
            data=data,
            pending=float(pending),
        )

    @router.callback_query(
        AddWatch.waiting_low_threshold_confirmation,
        F.data == "lowthr:edit",
    )
    async def edit_low_threshold(callback: CallbackQuery, state: FSMContext) -> None:
        await state.update_data(pending_threshold=None)
        await state.set_state(AddWatch.custom_price)
        await callback.answer()
        await callback.message.answer(
            "Введите новую цену-порог числом, например <code>15000</code>",
            parse_mode="HTML",
            reply_markup=kb.cancel_kb(),
        )

    @router.callback_query(
        AddWatch.waiting_low_threshold_confirmation,
        F.data == "lowthr:presets",
    )
    async def presets_low_threshold(callback: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        await state.update_data(pending_threshold=None)
        cheap = data.get("band_cheap_max")
        typical = data.get("band_typical")
        draft_id = data.get("draft_id") or "draft"
        await callback.answer()
        if cheap is None or typical is None:
            await state.set_state(AddWatch.custom_price)
            await callback.message.answer(
                "Ориентир недоступен. Введите порог числом, например <code>15000</code>",
                parse_mode="HTML",
                reply_markup=kb.cancel_kb(),
            )
            return
        await state.set_state(None)
        await callback.message.answer(
            "Выберите порог по рынку или введите свою сумму.",
            reply_markup=kb.threshold_kb(str(draft_id), int(cheap), int(typical)),
        )

    @router.message(Command("watch"))
    async def cmd_watch(message: Message, command: CommandObject, state: FSMContext) -> None:
        args = (command.args or "").strip()
        if not args:
            await start_add(message, state)
            return

        await get_location_directory().ensure_loaded()
        # Поддержка: /watch Москва Анталья 12000 [дата]
        # и /watch MOW AYT 12000 [дата]
        tokens = args.split()
        # Собираем origin/dest: если первый токен IATA — два IATA, иначе два слова-города
        origin_text: str
        dest_text: str
        rest: list[str]
        if len(tokens) >= 2 and re.fullmatch(r"[A-Za-z]{3}", tokens[0]) and re.fullmatch(r"[A-Za-z]{3}", tokens[1]):
            origin_text, dest_text, rest = tokens[0], tokens[1], tokens[2:]
        elif len(tokens) >= 2:
            origin_text, dest_text, rest = tokens[0], tokens[1], tokens[2:]
        else:
            await start_add(message, state)
            return

        origin, origin_cands = await resolve_place(origin_text)
        destination, dest_cands = await resolve_place(dest_text)
        if not origin:
            if origin_cands:
                await state.clear()
                await state.set_state(AddWatch.origin)
                await _ask_place_choice(
                    message, origin_cands, state, prefix="pick_origin", title="Уточните город вылета."
                )
                return
            await message.answer(f"Не распознал откуда: <b>{origin_text}</b>", parse_mode="HTML")
            return
        if not destination:
            if dest_cands:
                await state.clear()
                await state.update_data(
                    origin_code=origin.code,
                    origin_name=origin.name,
                    origin_kind=origin.kind,
                    origin_search=",".join(origin.search_codes),
                )
                await state.set_state(AddWatch.destination)
                await _ask_place_choice(
                    message, dest_cands, state, prefix="pick_dest", title="Уточните город прилёта."
                )
                return
            await message.answer(f"Не распознал куда: <b>{dest_text}</b>", parse_mode="HTML")
            return

        max_price = None
        depart_date = None
        if rest:
            maybe_price = _parse_price(rest[0])
            maybe_date = _parse_date(rest[0])
            if maybe_date and (maybe_price is None or "." in rest[0] or "-" in rest[0]):
                # ambiguous number dates rare; prefer date if parseable as date with separators
                if "-" in rest[0] or "." in rest[0]:
                    depart_date = maybe_date
                elif maybe_price is not None:
                    max_price = maybe_price
            elif maybe_price is not None:
                max_price = maybe_price
            elif maybe_date is not None:
                depart_date = maybe_date
        if len(rest) >= 2:
            depart_date = _parse_date(rest[1]) or depart_date
            if max_price is None:
                max_price = _parse_price(rest[1])

        data = {
            "origin_code": origin.code,
            "origin_name": origin.name,
            "origin_kind": origin.kind,
            "origin_search": ",".join(origin.search_codes),
            "destination_code": destination.code,
            "destination_name": destination.name,
            "destination_kind": destination.kind,
            "destination_search": ",".join(destination.search_codes),
            "depart_date": depart_date.isoformat() if depart_date else None,
            "return_date": None,
            "adults": 1,
            "children": 0,
            "infants": 0,
        }
        await state.clear()
        await state.update_data(**data)

        if max_price is not None:
            try:
                _, band = await _fetch_quote_band(
                    provider,
                    origin,
                    destination,
                    depart_date,
                    settings.currency,
                )
            except Exception:
                band = None
            if band is not None:
                await state.update_data(
                    band_cheap_max=float(band.cheap_max),
                    band_typical=float(band.typical),
                    band_expensive_min=float(band.expensive_min),
                    band_sample_size=int(band.sample_size),
                )
            data = await state.get_data()
            await _offer_or_create_watch(
                target=message,
                telegram_id=message.from_user.id,
                username=message.from_user.username,
                settings=settings,
                provider=provider,
                state=state,
                data=data,
                max_price=max_price,
            )
            return

        if depart_date is not None:
            await _ask_trip_type(message, state, depart_date)
        else:
            await state.set_state(AddWatch.depart_date)
            await message.answer(
                f"Маршрут <b>{origin.short_label} → {destination.short_label}</b>\n"
                "Введите дату или нажмите «Любая дата».",
                parse_mode="HTML",
                reply_markup=kb.skip_date_kb(),
            )

    async def _render_watch_card(message: Message, w: Watch, title: str | None = None) -> None:
        quote = None
        band = None
        try:
            quote = await provider.get_trip_quote(
                w.origin_codes,
                w.destination_codes,
                depart_date=w.depart_date,
                return_date=w.return_date,
                adults=w.adults,
                children=w.children,
                infants=w.infants,
                currency=w.currency.lower(),
            )
            band = await provider.get_trip_band(
                w.origin_codes,
                w.destination_codes,
                depart_date=w.depart_date,
                return_date=w.return_date,
                adults=w.adults,
                children=w.children,
                infants=w.infants,
                currency=w.currency.lower(),
            )
            band = align_band_to_quote(band, quote)
        except Exception:
            pass
        if quote is None and w.last_price is not None:
            quote = PriceQuote(
                price=w.last_price,
                currency=w.currency,
                source="cache",
                origin_code=w.last_origin_airport,
                destination_code=w.last_destination_airport,
                adults=w.adults,
                children=w.children,
                infants=w.infants,
                return_date=w.return_date,
            )
        link = build_affiliate_url(
            w.origin,
            w.destination,
            settings.affiliate_marker,
            w.depart_date,
            return_date=w.return_date,
            adults=w.adults,
            children=w.children,
            infants=w.infants,
        )
        text = fmt.format_price_card(
            origin=w.origin,
            destination=w.destination,
            depart_date=w.depart_date,
            quote=quote,
            band=band,
            threshold=w.max_price,
            title=title,
            watch_id=w.id,
            origin_name=w.origin_name,
            destination_name=w.destination_name,
            return_date=w.return_date,
            adults=w.adults,
            children=w.children,
            infants=w.infants,
            flexibility_days=int(getattr(w, "flexibility_days", 0) or 0),
            checked_at=getattr(w, "last_checked_at", None),
            display_timezone=settings.display_tz,
        )
        await message.answer(
            text,
            parse_mode="HTML",
            reply_markup=kb.watch_actions_kb(w.id, link),
            disable_web_page_preview=True,
        )

    @router.message(Command("list"))
    @router.message(F.text == kb.BTN_MY_WATCHES)
    @router.callback_query(F.data == "menu:list")
    async def cmd_list(event: Message | CallbackQuery) -> None:
        user = event.from_user
        if isinstance(event, CallbackQuery):
            await event.answer()
            message = event.message
        else:
            message = event

        async with session_scope() as session:
            db_user = await repo.get_or_create_user(session, telegram_id=user.id, username=user.username)
            watches = list(await repo.list_watches(session, db_user.id))

        if not watches:
            await message.answer(
                fmt.format_empty_watches_message(),
                reply_markup=kb.list_empty_kb(),
            )
            return

        await message.answer(
            fmt.format_watches_list_header(len(watches)),
            parse_mode="HTML",
            reply_markup=menu(),
        )
        for w in watches:
            await _render_watch_card(message, w)

    @router.message(Command("unwatch"))
    async def cmd_unwatch(message: Message, command: CommandObject) -> None:
        args = (command.args or "").strip()
        if not args.isdigit():
            await message.answer("Формат: /unwatch ID\nИли удалите кнопкой в «Мои подписки».")
            return
        watch_id = int(args)
        async with session_scope() as session:
            user = await repo.get_or_create_user(
                session, telegram_id=message.from_user.id, username=message.from_user.username
            )
            ok = await repo.deactivate_watch(session, user.id, watch_id)
        await message.answer(
            f"Подписка #{watch_id} удалена." if ok else "Не нашёл такую подписку.",
            reply_markup=menu(),
        )

    @router.callback_query(F.data.startswith("wdel:"))
    async def cb_delete(callback: CallbackQuery) -> None:
        watch_id = int(callback.data.split(":")[1])
        async with session_scope() as session:
            user = await repo.get_or_create_user(
                session, telegram_id=callback.from_user.id, username=callback.from_user.username
            )
            ok = await repo.deactivate_watch(session, user.id, watch_id)
        await callback.answer("Удалено" if ok else "Не найдено")
        if ok:
            await callback.message.edit_text(f"🗑 Подписка <code>#{watch_id}</code> удалена.", parse_mode="HTML")

    @router.callback_query(F.data.startswith("wshare:"))
    async def cb_share(callback: CallbackQuery) -> None:
        from datetime import timedelta

        from flypingavia.bot.share_tokens import build_share_payload
        from flypingavia.bot.start_payload import build_telegram_start_link

        watch_id = int(callback.data.split(":")[1])
        bot_username = settings.telegram_bot_username
        if not bot_username:
            await callback.answer(
                "Ссылки пока недоступны: не задан TELEGRAM_BOT_USERNAME",
                show_alert=True,
            )
            return
        now = datetime.now(timezone.utc)
        expires = now + timedelta(hours=settings.watch_share_ttl_hours)
        try:
            async with session_scope() as session:
                user = await repo.get_or_create_user(
                    session,
                    telegram_id=callback.from_user.id,
                    username=callback.from_user.username,
                )
                _row, raw = await repo.create_watch_share_token(
                    session,
                    watch_id=watch_id,
                    owner_user_id=user.id,
                    expires_at=expires,
                    max_uses=settings.watch_share_max_uses,
                    now=now,
                )
                payload = build_share_payload(raw)
                url = build_telegram_start_link(
                    bot_username=bot_username, payload=payload
                )
        except LookupError:
            await callback.answer("Подписка не найдена", show_alert=True)
            return
        except ValueError:
            await callback.answer("Не удалось создать ссылку", show_alert=True)
            return
        logging.getLogger("flypingavia.bot").info(
            "Watch share created: watch_id=%s", watch_id
        )
        await callback.answer()
        await callback.message.answer(
            fmt.format_share_link_message(url, ttl_hours=settings.watch_share_ttl_hours),
            parse_mode="HTML",
            reply_markup=kb.share_link_kb(url),
            disable_web_page_preview=True,
        )

    @router.callback_query(F.data.startswith("wshare_revoke:"))
    async def cb_share_revoke(callback: CallbackQuery) -> None:
        watch_id = int(callback.data.split(":")[1])
        now = datetime.now(timezone.utc)
        async with session_scope() as session:
            user = await repo.get_or_create_user(
                session,
                telegram_id=callback.from_user.id,
                username=callback.from_user.username,
            )
            n = await repo.revoke_all_watch_shares(
                session,
                watch_id=watch_id,
                owner_user_id=user.id,
                now=now,
            )
        if n == 0:
            await callback.answer("Нет активных ссылок или подписка не найдена", show_alert=True)
            return
        logging.getLogger("flypingavia.bot").info(
            "Watch shares revoked: watch_id=%s count=%s", watch_id, n
        )
        await callback.answer(f"Отозвано ссылок: {n}")

    @router.callback_query(F.data.startswith("share_confirm:"))
    async def cb_share_confirm_legacy(callback: CallbackQuery) -> None:
        """Старый формат share_confirm:<id> без proof — отклоняем."""
        from flypingavia.bot.share_tokens import INVALID_SHARE_MESSAGE

        await callback.answer()
        await callback.message.answer(INVALID_SHARE_MESSAGE, reply_markup=menu())

    @router.callback_query(F.data.startswith("sc:"))
    async def cb_share_confirm(callback: CallbackQuery) -> None:
        from flypingavia.bot.share_tokens import (
            INVALID_SHARE_MESSAGE,
            OWN_SHARE_MESSAGE,
            verify_share_callback_proof,
        )

        proof = callback.data or ""
        now = datetime.now(timezone.utc)
        share_id = verify_share_callback_proof(
            proof,
            telegram_user_id=callback.from_user.id,
            secret=settings.watch_share_callback_secret,
            now=now,
        )
        if share_id is None:
            await callback.answer()
            await callback.message.answer(INVALID_SHARE_MESSAGE, reply_markup=menu())
            return

        created_new = False
        is_owner = False
        invalid = False
        new_watch_id: int | None = None
        recipient_db_id: int | None = None
        async with session_scope() as session:
            user = await repo.get_or_create_user(
                session,
                telegram_id=callback.from_user.id,
                username=callback.from_user.username,
            )
            recipient_db_id = user.id
            result = await repo.clone_watch_from_verified_share(
                session,
                share_id=share_id,
                recipient_user_id=user.id,
                now=now,
            )
            invalid = result.invalid
            is_owner = result.is_owner
            created_new = result.created_new
            if result.watch is not None:
                new_watch_id = result.watch.id
        if invalid or new_watch_id is None:
            await callback.answer()
            await callback.message.answer(INVALID_SHARE_MESSAGE, reply_markup=menu())
            return
        if is_owner:
            await callback.answer()
            await callback.message.answer(OWN_SHARE_MESSAGE, reply_markup=menu())
            return
        logging.getLogger("flypingavia.bot").info(
            "Watch share redeemed: share_id=%s recipient_user_id=%s",
            share_id,
            recipient_db_id,
        )
        await callback.answer("Подписка создана" if created_new else "Уже создана")
        async with session_scope() as session:
            watch = await session.get(Watch, new_watch_id)
        if watch is not None:
            await _render_watch_card(
                callback.message,
                watch,
                title="✅ Подписка создана" if created_new else "✅ Подписка уже есть",
            )

    @router.callback_query(F.data == "share_cancel")
    async def cb_share_cancel(callback: CallbackQuery) -> None:
        await callback.answer("Ок")
        await callback.message.answer("Хорошо. Можно создать свою подписку позже.", reply_markup=menu())

    @router.callback_query(F.data.startswith("wcheck:"))
    async def cb_check_one(callback: CallbackQuery) -> None:
        watch_id = int(callback.data.split(":")[1])
        await callback.answer("Обновляю…")
        async with session_scope() as session:
            user = await repo.get_or_create_user(
                session, telegram_id=callback.from_user.id, username=callback.from_user.username
            )
            watches = await repo.list_watches(session, user.id)
            watch = next((w for w in watches if w.id == watch_id), None)
            if watch is None:
                await callback.message.answer("Подписка не найдена.")
                return
            snapshot = watch

        flex = int(getattr(snapshot, "flexibility_days", 0) or 0)
        try:
            result = await search_flexible_trip(
                provider,
                origins=snapshot.origin_codes,
                destinations=snapshot.destination_codes,
                depart_date=snapshot.depart_date,
                return_date=snapshot.return_date,
                flexibility_days=flex,
                adults=snapshot.adults,
                children=snapshot.children,
                infants=snapshot.infants,
                currency=snapshot.currency.lower(),
            )
        except Exception:
            logger.exception("Manual check failed watch_id=%s", watch_id)
            await callback.message.answer(
                "Не удалось проверить цены. Попробуйте позже.",
            )
            async with session_scope() as session:
                fresh = await session.get(Watch, watch_id)
            if fresh is not None:
                await _render_watch_card(callback.message, fresh, title="🔎 Актуальная цена")
            return

        checked_at = datetime.now(timezone.utc)
        async with session_scope() as session:
            fresh = await session.get(Watch, watch_id)
            if fresh is None or not fresh.is_active:
                await callback.message.answer("Подписка не найдена.")
                return
            fresh.last_checked_at = checked_at
            if result is not None and result.quote is not None:
                fresh.last_price = result.quote.price
                fresh.last_origin_airport = result.quote.origin_code
                fresh.last_destination_airport = result.quote.destination_code

        async with session_scope() as session:
            updated = await session.get(Watch, watch_id)
        if updated is not None:
            await _render_watch_card(callback.message, updated, title="🔎 Актуальная цена")

    @router.message(Command("check"))
    @router.message(F.text == kb.BTN_CHECK_PRICES)
    async def cmd_check(message: Message) -> None:
        await message.answer("Проверяю цены по вашим подпискам…", reply_markup=menu())
        alerts = await checker.run_once()
        async with session_scope() as session:
            user = await repo.get_or_create_user(
                session, telegram_id=message.from_user.id, username=message.from_user.username
            )
            watches = list(await repo.list_watches(session, user.id))

        if not watches:
            await message.answer("Нет активных подписок.", reply_markup=kb.list_empty_kb())
            return

        for w in watches:
            await _render_watch_card(message, w)

        if alerts:
            await message.answer(f"Алертов отправлено: {alerts}")

    @router.message(StateFilter(None), F.text)
    async def fallback(message: Message) -> None:
        await message.answer(
            "Выберите действие на клавиатуре или нажмите ℹ️ Помощь",
            reply_markup=menu(),
        )

    return router


def create_dispatcher(settings: Settings, bot: Bot) -> tuple[Dispatcher, PriceChecker]:
    provider = build_price_provider(settings)
    checker = PriceChecker(bot=bot, settings=settings, provider=provider)
    dp = Dispatcher(storage=MemoryStorage())

    # Closed owner admin dashboard (auth via ADMIN_TELEGRAM_USER_IDS).
    from flypingavia.bot.admin_dashboard import create_admin_dashboard_router

    dp.include_router(create_admin_dashboard_router(settings, bot))

    if settings.beta_enabled:
        from flypingavia.bot.beta_handlers import create_beta_router

        # Beta router before main so FSM (/bug, survey text) wins over fallback.
        dp.include_router(create_beta_router(settings, bot))
    dp.include_router(create_router(settings, checker, provider))
    return dp, checker
