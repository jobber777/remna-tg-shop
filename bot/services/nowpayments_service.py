import logging
import json
import hmac
import hashlib
from typing import Optional, Dict, Any, TypedDict

from aiogram import Bot
from aiohttp import web, ClientSession
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from config.settings import Settings
from bot.middlewares.i18n import JsonI18n
from bot.services.subscription_service import SubscriptionService
from bot.services.referral_service import ReferralService
from bot.keyboards.inline.user_keyboards import get_connect_and_main_keyboard
from bot.services.notification_service import NotificationService
from db.dal import payment_dal, user_dal
from bot.utils.text_sanitizer import sanitize_display_name, username_for_display
from bot.utils.config_link import prepare_config_links
from datetime import datetime
from bot.app.web.nowpayments_pay_page import build_nowpayments_pay_token


class NowPaymentsCreateResult(TypedDict, total=False):
    payment_db_id: int
    payment_id: str
    invoice_url: str
    payment_url: str
    pay_url: str
    hosted_url: str
    pay_address: str
    pay_amount: float
    pay_currency: str
    price_amount: float
    price_currency: str
    valid_until: str


class NOWPaymentsService:
    """NOWPayments cryptocurrency payment service integration.
    Documentation: https://documenter.getpostman.com/view/7907941/2s93JRVQ8b
    """

    API_BASE_URL = "https://api.nowpayments.io/v1"
    SANDBOX_API_BASE_URL = "https://api-sandbox.nowpayments.io/v1"

    def __init__(
        self,
        api_key: Optional[str],
        ipn_secret: Optional[str],
        bot: Bot,
        settings: Settings,
        i18n: JsonI18n,
        async_session_factory: sessionmaker,
        subscription_service: SubscriptionService,
        referral_service: ReferralService,
    ):
        self.api_key = api_key
        self.ipn_secret = ipn_secret
        self.bot = bot
        self.settings = settings
        self.i18n = i18n
        self.async_session_factory = async_session_factory
        self.subscription_service = subscription_service
        self.referral_service = referral_service
        self.configured = bool(api_key and ipn_secret)

        explicit_base_url = getattr(settings, "NOWPAYMENTS_API_BASE_URL", None)
        if explicit_base_url:
            self.api_base_url = str(explicit_base_url).rstrip("/")
        else:
            self.api_base_url = (
                self.SANDBOX_API_BASE_URL
                if getattr(settings, "NOWPAYMENTS_SANDBOX", False)
                else self.API_BASE_URL
            )

        if not self.configured:
            logging.warning("NOWPayments API key or IPN secret not provided. NOWPayments disabled")

    async def _make_request(
        self,
        method: str,
        endpoint: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Make an API request to NOWPayments."""
        if not self.configured:
            logging.error("NOWPayments not configured")
            return None

        url = f"{self.api_base_url}/{endpoint}"
        headers = {
            "x-api-key": self.api_key,
            "Content-Type": "application/json",
        }

        try:
            async with ClientSession() as session:
                if method.upper() == "GET":
                    async with session.get(url, headers=headers) as response:
                        response_data = await response.json()
                        if response.status != 200:
                            logging.error(f"NOWPayments API error: {response.status} - {response_data}")
                            return None
                        return response_data
                elif method.upper() == "POST":
                    async with session.post(url, headers=headers, json=data) as response:
                        response_data = await response.json()
                        if response.status not in [200, 201]:
                            logging.error(f"NOWPayments API error: {response.status} - {response_data}")
                            return None
                        # Helpful debug when provider response doesn't contain expected URL fields
                        logging.info(
                            "NOWPayments API response for %s %s: keys=%s",
                            method.upper(),
                            endpoint,
                            sorted(list(response_data.keys())) if isinstance(response_data, dict) else type(response_data),
                        )
                        return response_data
        except Exception as e:
            logging.error(f"NOWPayments request failed: {e}", exc_info=True)
            return None

    async def get_available_currencies(self) -> Optional[list]:
        """Get list of available cryptocurrencies."""
        response = await self._make_request("GET", "currencies")
        if response and "currencies" in response:
            return response["currencies"]
        return None

    async def get_minimum_payment_amount(self, currency: str) -> Optional[float]:
        """Get minimum payment amount for a currency."""
        response = await self._make_request("GET", f"min-amount?currency_from={currency}&currency_to={currency}")
        if response and "min_amount" in response:
            return float(response["min_amount"])
        return None

    async def create_payment(
        self,
        session: AsyncSession,
        user_id: int,
        months: float,
        price_amount: float,
        price_currency: str,
        pay_currency: Optional[str],
        description: str,
        sale_mode: str = "subscription",
    ) -> Optional[NowPaymentsCreateResult]:
        """Create a NOWPayments payment.

        Returns a dict that may contain either a URL (invoice_url/payment_url/pay_url)
        or address-based payment details (pay_address/pay_amount/pay_currency).
        """
        if not self.configured:
            logging.error("NOWPayments not configured")
            return None

        # Create pending payment in DB
        try:
            payment_record = await payment_dal.create_payment_record(
                session,
                {
                    "user_id": user_id,
                    "amount": float(price_amount),
                    "currency": price_currency,
                    "status": "pending_nowpayments",
                    "description": description,
                    "subscription_duration_months": int(months) if sale_mode != "traffic" else 0,
                    "provider": "nowpayments",
                },
            )
            await session.commit()
        except Exception as e:
            await session.rollback()
            logging.error(f"Failed to create nowpayments payment record for user {user_id}: {e}", exc_info=True)
            return None

        # Prepare order data for callback
        order_data = {
            "user_id": str(user_id),
            "subscription_months": str(months),
            "payment_db_id": str(payment_record.payment_id),
            "sale_mode": sale_mode,
            "traffic_gb": str(months) if sale_mode == "traffic" else None,
        }

        # Create payment request
        payment_data: Dict[str, Any] = {
            "price_amount": price_amount,
            "price_currency": price_currency,
            "ipn_callback_url": self.settings.nowpayments_full_webhook_url,
            "order_id": str(payment_record.payment_id),
            "order_description": description,
            "success_url": self.settings.NOWPAYMENTS_SUCCESS_URL or f"https://t.me/{(await self.bot.get_me()).username}",
            "cancel_url": self.settings.NOWPAYMENTS_CANCEL_URL or f"https://t.me/{(await self.bot.get_me()).username}",
        }

        # pay_currency is optional in NOWPayments: when omitted, payer can choose crypto on hosted checkout
        if pay_currency:
            payment_data["pay_currency"] = pay_currency

        # Sandbox-only: allow simulation of payment result
        sandbox_case = getattr(self.settings, "NOWPAYMENTS_SANDBOX_CASE", None)
        if getattr(self.settings, "NOWPAYMENTS_SANDBOX", False) and sandbox_case:
            payment_data["case"] = sandbox_case

        response = await self._make_request("POST", "payment", payment_data)

        if not response:
            logging.error("NOWPayments payment creation failed: empty response")
            return None

        if "payment_id" not in response:
            logging.error("NOWPayments payment creation failed: missing payment_id. Response: %s", response)
            return None

        # Update payment record with provider payment ID
        try:
            await payment_dal.update_provider_payment_and_status(
                session,
                payment_record.payment_id,
                str(response["payment_id"]),
                response.get("payment_status", "waiting"),
            )
            # Store address-based details for our hosted payment page
            valid_until_dt = None
            try:
                if response.get("valid_until"):
                    valid_until_dt = datetime.fromisoformat(str(response["valid_until"]).replace("Z", "+00:00"))
            except Exception:
                valid_until_dt = None

            try:
                await payment_dal.update_nowpayments_payment_details(
                    session,
                    payment_record.payment_id,
                    pay_address=response.get("pay_address"),
                    pay_amount=response.get("pay_amount"),
                    pay_currency=response.get("pay_currency"),
                    valid_until=valid_until_dt,
                )
            except Exception:
                # Non-fatal: payment still exists, details can be missing
                logging.warning(
                    "Failed to store NOWPayments payment details for payment_db_id=%s",
                    payment_record.payment_id,
                    exc_info=True,
                )
            await session.commit()
        except Exception as e:
            await session.rollback()
            logging.error(f"Failed to update nowpayments payment record: {e}", exc_info=True)
            return None

        # Return both URL (if present) and address payment details (if present)
        result: NowPaymentsCreateResult = {}
        result["payment_db_id"] = int(payment_record.payment_id)
        for key in (
            "payment_id",
            "invoice_url",
            "payment_url",
            "pay_url",
            "pay_address",
            "pay_amount",
            "pay_currency",
            "price_amount",
            "price_currency",
            "valid_until",
        ):
            if key in response and response.get(key) is not None:
                result[key] = response.get(key)  # type: ignore

        # Hosted payment page (our own)
        try:
            if self.settings.payment_base_url:
                token = build_nowpayments_pay_token(self.settings, payment_record.payment_id)
                result["hosted_url"] = f"{self.settings.payment_base_url.rstrip('/')}/pay/nowpayments/{token}"
        except Exception:
            # Non-fatal
            logging.warning(
                "Failed to build hosted payment URL for payment_db_id=%s",
                payment_record.payment_id,
                exc_info=True,
            )

        # Log a clear message when only address-based details are available
        if not (result.get("invoice_url") or result.get("payment_url") or result.get("pay_url")):
            if result.get("pay_address") and result.get("pay_amount") and result.get("pay_currency"):
                logging.info(
                    "NOWPayments created without URL. Using address payment details: %s %s -> %s",
                    result.get("pay_amount"),
                    result.get("pay_currency"),
                    result.get("pay_address"),
                )
            else:
                logging.error(
                    "NOWPayments response missing both URL and address payment details. Response: %s",
                    response,
                )

        return result

    def _verify_ipn_signature(self, request_data: bytes, signature: str) -> bool:
        """Verify the IPN callback signature."""
        if not self.ipn_secret:
            logging.warning("NOWPayments IPN secret not configured, skipping signature verification")
            return True

        try:
            # NOWPayments expects the signature to be calculated on the sorted JSON
            sorted_data = json.dumps(json.loads(request_data), sort_keys=True, separators=(',', ':'))
            expected_signature = hmac.new(
                self.ipn_secret.encode('utf-8'),
                sorted_data.encode('utf-8'),
                hashlib.sha512
            ).hexdigest()

            is_valid = hmac.compare_digest(signature, expected_signature)
            
            if not is_valid:
                logging.warning(f"NOWPayments signature mismatch. Received: {signature[:20]}..., Expected: {expected_signature[:20]}...")
                logging.debug(f"Sorted data used for signature: {sorted_data[:200]}...")
            
            return is_valid
        except Exception as e:
            logging.error(f"Error verifying NOWPayments signature: {e}", exc_info=True)
            return False

    async def process_webhook(self, request: web.Request) -> web.Response:
        """Process NOWPayments IPN webhook."""
        if not self.configured:
            logging.warning("NOWPayments webhook received but service not configured")
            return web.Response(status=503, text="service_not_configured")

        # Verify signature
        signature = request.headers.get("x-nowpayments-sig", "")
        request_body = await request.read()

        # Verify webhook signature (enabled by default; can be disabled via env for debugging)
        if getattr(self.settings, "NOWPAYMENTS_VERIFY_SIGNATURE", True):
            if not self._verify_ipn_signature(request_body, signature):
                logging.warning("NOWPayments webhook signature verification failed")
                return web.Response(status=400, text="invalid_signature")
        else:
            logging.warning("NOWPayments webhook signature verification SKIPPED (NOWPAYMENTS_VERIFY_SIGNATURE=false)")

        try:
            data = json.loads(request_body)
        except json.JSONDecodeError:
            logging.error("Invalid JSON in NOWPayments webhook")
            return web.Response(status=400, text="invalid_json")

        payment_status = data.get("payment_status")
        order_id = data.get("order_id")
        payment_id = data.get("payment_id")

        if not order_id:
            logging.warning("NOWPayments webhook missing order_id")
            return web.Response(status=400, text="missing_order_id")

        # Only process finished/confirmed payments
        if payment_status not in ["finished", "confirmed"]:
            logging.info(f"NOWPayments payment {payment_id} status: {payment_status}, skipping")
            return web.Response(status=200, text="ok")

        try:
            payment_db_id = int(order_id)
        except ValueError:
            logging.error(f"Invalid order_id format: {order_id}")
            return web.Response(status=400, text="invalid_order_id")

        # Process the payment
        async with self.async_session_factory() as session:
            try:
                # Get payment record
                # payment_dal uses get_payment_by_db_id (payment_id column)
                payment_record = await payment_dal.get_payment_by_db_id(session, payment_db_id)
                if not payment_record:
                    logging.error(f"Payment record {payment_db_id} not found")
                    return web.Response(status=404, text="payment_not_found")

                # Check if already processed
                if payment_record.status == "succeeded":
                    logging.info(f"Payment {payment_db_id} already processed")
                    return web.Response(status=200, text="already_processed")

                user_id = payment_record.user_id
                months = payment_record.subscription_duration_months or 0
                # price_amount/price_currency = original (fiat) price, pay_amount/pay_currency = crypto
                price_amount = float(data.get("price_amount", payment_record.amount))
                price_currency = str(data.get("price_currency", payment_record.currency or "USD"))
                pay_amount = data.get("pay_amount")
                pay_currency = str(data.get("pay_currency", "CRYPTO"))
                sale_mode = "traffic" if self.settings.traffic_sale_mode and months == 0 else "subscription"
                traffic_gb = months if sale_mode == "traffic" else None

                # Update payment status
                await payment_dal.update_provider_payment_and_status(
                    session,
                    payment_db_id,
                    str(payment_id),
                    "succeeded",
                )

                # Activate subscription
                activation = await self.subscription_service.activate_subscription(
                    session,
                    user_id,
                    int(months) if sale_mode != "traffic" else 0,
                    price_amount,
                    payment_db_id,
                    provider="nowpayments",
                    sale_mode=sale_mode,
                    traffic_gb=traffic_gb if sale_mode == "traffic" else None,
                )

                # Apply referral bonuses
                referral_bonus = None
                if sale_mode != "traffic":
                    referral_bonus = await self.referral_service.apply_referral_bonuses_for_payment(
                        session,
                        user_id,
                        int(months) or 1,
                        current_payment_db_id=payment_db_id,
                        skip_if_active_before_payment=False,
                    )

                await session.commit()

                # Send success message to user
                db_user = await user_dal.get_user_by_id(session, user_id)
                lang = db_user.language_code if db_user and db_user.language_code else self.settings.DEFAULT_LANGUAGE
                _ = lambda k, **kw: self.i18n.gettext(lang, k, **kw)

                raw_config_link = activation.get("subscription_url") if activation else None
                display_link, button_link = await prepare_config_links(self.settings, raw_config_link)
                config_link_text = display_link or _("config_link_not_available")
                final_end = activation.get("end_date")
                applied_days = 0

                if referral_bonus and referral_bonus.get("referee_new_end_date"):
                    final_end = referral_bonus["referee_new_end_date"]
                    applied_days = referral_bonus.get("referee_bonus_applied_days", 0)

                if sale_mode == "traffic":
                    text = _("payment_successful_traffic_full",
                             traffic_gb=str(int(traffic_gb)) if float(traffic_gb).is_integer() else f"{traffic_gb:g}",
                             end_date=final_end.strftime('%Y-%m-%d') if final_end else "—",
                             config_link=config_link_text)
                elif applied_days:
                    inviter_name_display = _("friend_placeholder")
                    if db_user and db_user.referred_by_id:
                        inviter = await user_dal.get_user_by_id(session, db_user.referred_by_id)
                        if inviter:
                            safe_name = sanitize_display_name(inviter.first_name) if inviter.first_name else None
                            if safe_name:
                                inviter_name_display = safe_name
                            elif inviter.username:
                                inviter_name_display = username_for_display(inviter.username, with_at=False)
                    text = _("payment_successful_with_referral_bonus_full",
                             months=int(months),
                             base_end_date=activation["end_date"].strftime('%Y-%m-%d'),
                             bonus_days=applied_days,
                             final_end_date=final_end.strftime('%Y-%m-%d'),
                             inviter_name=inviter_name_display,
                             config_link=config_link_text)
                else:
                    text = _("payment_successful_full",
                             months=int(months),
                             end_date=final_end.strftime('%Y-%m-%d') if final_end else "—",
                             config_link=config_link_text)

                markup = get_connect_and_main_keyboard(
                    lang,
                    self.i18n,
                    self.settings,
                    display_link,
                    connect_button_url=button_link,
                    preserve_message=True,
                )

                try:
                    await self.bot.send_message(
                        user_id,
                        text,
                        reply_markup=markup,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )
                except Exception as e:
                    logging.error(f"Failed to send NOWPayments success message: {e}")

                # Send notification about payment
                try:
                    notification_service = NotificationService(self.bot, self.settings, self.i18n)
                    user = await user_dal.get_user_by_id(session, user_id)
                    await notification_service.notify_payment_received(
                        user_id=user_id,
                        # crypto actually paid (for reference)
                        amount=float(pay_amount) if pay_amount is not None else price_amount,
                        currency=pay_currency,
                        months=int(months) if sale_mode != "traffic" else 0,
                        traffic_gb=traffic_gb if sale_mode == "traffic" else None,
                        payment_provider="nowpayments",
                        username=user.username if user else None,
                        # original fiat price (main display)
                        original_amount=price_amount,
                        original_currency=price_currency,
                    )
                except Exception as e:
                    logging.error(f"Failed to send nowpayments payment notification: {e}", exc_info=True)

                return web.Response(status=200, text="ok")

            except Exception as e:
                await session.rollback()
                logging.error(f"Failed to process NOWPayments webhook: {e}", exc_info=True)
                return web.Response(status=500, text="processing_error")


async def nowpayments_webhook_route(request: web.Request) -> web.Response:
    """NOWPayments webhook route handler."""
    service: NOWPaymentsService = request.app.get("nowpayments_service")
    if not service:
        return web.Response(status=503, text="service_not_available")
    return await service.process_webhook(request)
