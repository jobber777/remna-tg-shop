from typing import Optional

from aiogram import F, Router, types
from sqlalchemy.ext.asyncio import AsyncSession

from bot.keyboards.inline.user_keyboards import (
    get_payment_url_keyboard,
    get_nowpayments_manual_payment_keyboard,
    get_nowpayments_currency_choice_keyboard,
)
from bot.middlewares.i18n import JsonI18n
from bot.services.nowpayments_service import NOWPaymentsService
from config.settings import Settings
from bot.app.web.nowpayments_pay_page import build_nowpayments_pay_token

router = Router(name="user_subscription_payments_nowpayments_router")


@router.callback_query(F.data == "np_copy_addr")
async def nowpayments_copy_address_handler(
    callback: types.CallbackQuery,
    settings: Settings,
    i18n_data: dict,
):
    """Show the last NOWPayments address in an alert for easy copy."""
    current_lang = i18n_data.get("current_language", settings.DEFAULT_LANGUAGE)
    i18n: Optional[JsonI18n] = i18n_data.get("i18n_instance")
    get_text = (lambda key, **kwargs: i18n.gettext(current_lang, key, **kwargs) if i18n else key)

    if not callback.message:
        return

    text = callback.message.text or callback.message.html_text or ""

    # In the manual payment message we render address as: "... <code>ADDRESS</code>"
    # There can be multiple <code> blocks in other messages, so we take the LAST one.
    import re
    codes = re.findall(r"<code>([^<]+)</code>", text)
    address = codes[-1] if codes else None
    if not address:
        try:
            await callback.answer(get_text("error_try_again"), show_alert=True)
        except Exception:
            pass
        return

    try:
        await callback.answer(f"{address}", show_alert=True)
    except Exception:
        pass


@router.callback_query(F.data.startswith("pay_nowpayments:"))
async def pay_nowpayments_callback_handler(
    callback: types.CallbackQuery,
    settings: Settings,
    i18n_data: dict,
    session: AsyncSession,
    nowpayments_service: NOWPaymentsService,
):
    current_lang = i18n_data.get("current_language", settings.DEFAULT_LANGUAGE)
    i18n: Optional[JsonI18n] = i18n_data.get("i18n_instance")
    get_text = (lambda key, **kwargs: i18n.gettext(current_lang, key, **kwargs) if i18n else key)

    if not i18n or not callback.message:
        try:
            await callback.answer(get_text("error_occurred_try_again"), show_alert=True)
        except Exception:
            pass
        return

    if not nowpayments_service or not getattr(nowpayments_service, "configured", False):
        try:
            await callback.answer(get_text("payment_service_unavailable_alert"), show_alert=True)
        except Exception:
            pass
        return

    # First step: show crypto currency choices
    try:
        _, data_payload = callback.data.split(":", 1)
        parts = data_payload.split(":")
        months = float(parts[0])
        price_amount = float(parts[1])
        sale_mode = parts[2] if len(parts) > 2 else "subscription"
    except (ValueError, IndexError):
        try:
            await callback.answer(get_text("error_try_again"), show_alert=True)
        except Exception:
            pass
        return

    try:
        await callback.message.edit_text(
            get_text("choose_nowpayments_currency"),
            reply_markup=get_nowpayments_currency_choice_keyboard(
                months=months,
                price=price_amount,
                lang=current_lang,
                i18n_instance=i18n,
                sale_mode=sale_mode,
            ),
        )
    except Exception:
        pass
    try:
        await callback.answer()
    except Exception:
        pass
    return


@router.callback_query(F.data.startswith("pay_nowpayments_ccy:"))
async def pay_nowpayments_currency_callback_handler(
    callback: types.CallbackQuery,
    settings: Settings,
    i18n_data: dict,
    session: AsyncSession,
    nowpayments_service: NOWPaymentsService,
):
    current_lang = i18n_data.get("current_language", settings.DEFAULT_LANGUAGE)
    i18n: Optional[JsonI18n] = i18n_data.get("i18n_instance")
    get_text = (lambda key, **kwargs: i18n.gettext(current_lang, key, **kwargs) if i18n else key)

    if not i18n or not callback.message:
        try:
            await callback.answer(get_text("error_occurred_try_again"), show_alert=True)
        except Exception:
            pass
        return

    if not nowpayments_service or not getattr(nowpayments_service, "configured", False):
        try:
            await callback.answer(get_text("payment_service_unavailable_alert"), show_alert=True)
        except Exception:
            pass
        return

    try:
        _, data_payload = callback.data.split(":", 1)
        parts = data_payload.split(":")
        months = float(parts[0])
        price_amount = float(parts[1])
        pay_currency = parts[2]
        sale_mode = parts[3] if len(parts) > 3 else "subscription"
    except (ValueError, IndexError):
        try:
            await callback.answer(get_text("error_try_again"), show_alert=True)
        except Exception:
            pass
        return

    user_id = callback.from_user.id
    human_value = str(int(months)) if float(months).is_integer() else f"{months:g}"
    payment_description = (
        get_text("payment_description_traffic", traffic_gb=human_value)
        if sale_mode == "traffic"
        else get_text("payment_description_subscription", months=int(months))
    )

    # pay_currency is chosen by user via keyboard
    price_currency = getattr(settings, "NOWPAYMENTS_PRICE_CURRENCY", "usd")

    create_result = await nowpayments_service.create_payment(
        session=session,
        user_id=user_id,
        months=months,
        price_amount=price_amount,
        price_currency=price_currency,
        pay_currency=pay_currency,
        description=payment_description,
        sale_mode=sale_mode,
    )

    payment_url = None
    pay_address = None
    pay_amount = None
    pay_currency_resp = None
    hosted_url = None
    if create_result:
        payment_url = (
            create_result.get("invoice_url")
            or create_result.get("payment_url")
            or create_result.get("pay_url")
        )
        hosted_url = create_result.get("hosted_url")
        pay_address = create_result.get("pay_address")
        pay_amount = create_result.get("pay_amount")
        pay_currency_resp = create_result.get("pay_currency")

    # Extra logging to troubleshoot missing URLs in production
    try:
        import logging
        logging.info(
            "NOWPayments create_payment result for user_id=%s months=%s amount=%s %s pay_currency=%s sale_mode=%s url_present=%s",
            user_id,
            months,
            price_amount,
            price_currency,
            pay_currency,
            sale_mode,
            bool(payment_url),
        )
    except Exception:
        pass

    if payment_url:
        try:
            await callback.message.edit_text(
                get_text(
                    key="payment_link_message_traffic" if sale_mode == "traffic" else "payment_link_message",
                    months=int(months),
                    traffic_gb=human_value,
                ),
                reply_markup=get_payment_url_keyboard(
                    payment_url,
                    current_lang,
                    i18n,
                    back_callback=f"subscribe_period:{human_value}",
                    back_text_key="back_to_payment_methods_button",
                ),
                disable_web_page_preview=False,
            )
        except Exception:
            try:
                await callback.message.answer(
                    get_text(
                        key="payment_link_message_traffic" if sale_mode == "traffic" else "payment_link_message",
                        months=int(months),
                        traffic_gb=human_value,
                    ),
                    reply_markup=get_payment_url_keyboard(
                        payment_url,
                        current_lang,
                        i18n,
                        back_callback=f"subscribe_period:{human_value}",
                        back_text_key="back_to_payment_methods_button",
                    ),
                    disable_web_page_preview=False,
                )
            except Exception:
                pass
        try:
            await callback.answer()
        except Exception:
            pass
        return

    # Prefer hosted payment page when available
    if hosted_url:
        # Also show address/amount for quick copy (some users prefer to pay directly in wallet)
        if pay_address and pay_amount and pay_currency_resp:
            try:
                text = (
                    get_text(
                        key="payment_link_message_traffic" if sale_mode == "traffic" else "payment_link_message",
                        months=int(months),
                        traffic_gb=human_value,
                    )
                    + "\n\n"
                    + get_text(
                        key="nowpayments_manual_payment_message",
                        pay_amount=pay_amount,
                        pay_currency=pay_currency_resp,
                        pay_address=pay_address,
                    )
                    + "\n\n"
                    + get_text(
                        key="nowpayments_payment_link_extra",
                        url=hosted_url,
                    )
                )
            except Exception:
                text = get_text(
                    key="payment_link_message_traffic" if sale_mode == "traffic" else "payment_link_message",
                    months=int(months),
                    traffic_gb=human_value,
                )
        else:
            text = get_text(
                key="payment_link_message_traffic" if sale_mode == "traffic" else "payment_link_message",
                months=int(months),
                traffic_gb=human_value,
            )

        try:
            await callback.message.edit_text(
                text,
                reply_markup=get_payment_url_keyboard(
                    hosted_url,
                    current_lang,
                    i18n,
                    back_callback=f"subscribe_period:{human_value}",
                    back_text_key="back_to_payment_methods_button",
                ),
                disable_web_page_preview=False,
                parse_mode="HTML",
            )
        except Exception:
            try:
                await callback.message.answer(
                    text,
                    reply_markup=get_payment_url_keyboard(
                        hosted_url,
                        current_lang,
                        i18n,
                        back_callback=f"subscribe_period:{human_value}",
                        back_text_key="back_to_payment_methods_button",
                    ),
                    disable_web_page_preview=False,
                    parse_mode="HTML",
                )
            except Exception:
                pass
        try:
            await callback.answer()
        except Exception:
            pass
        return

    # Fallback (should be rare): show raw address in Telegram
    if pay_address and pay_amount and pay_currency_resp:
        manual_text = get_text(
            key="nowpayments_manual_payment_message",
            pay_amount=pay_amount,
            pay_currency=pay_currency_resp,
            pay_address=pay_address,
        )
        try:
            await callback.message.edit_text(
                manual_text,
                reply_markup=get_nowpayments_manual_payment_keyboard(
                    pay_address=str(pay_address),
                    lang=current_lang,
                    i18n_instance=i18n,
                    back_callback=f"subscribe_period:{human_value}",
                    back_text_key="back_to_payment_methods_button",
                ),
                disable_web_page_preview=True,
                parse_mode="HTML",
            )
        except Exception:
            pass
        return

    try:
        await callback.answer(get_text("error_payment_gateway"), show_alert=True)
    except Exception:
        pass
