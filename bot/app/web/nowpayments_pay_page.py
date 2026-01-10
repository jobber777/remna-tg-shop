import base64
import hashlib
import hmac
import logging
from datetime import datetime, timezone
from urllib.parse import quote
from string import Template

from aiohttp import web

from db.dal import payment_dal
from config.settings import Settings


def _get_payment_link_secret(settings: Settings) -> str:
    # Prefer explicit secret; fallback to NOWPayments IPN secret
    return (
        settings.PAYMENT_LINK_SECRET
        or settings.NOWPAYMENTS_IPN_SECRET
        or ""
    )


def build_nowpayments_pay_token(settings: Settings, payment_db_id: int) -> str:
    """Token format: base64url("<id>.<sig>") where sig = HMAC_SHA256(secret, id)."""
    secret = _get_payment_link_secret(settings)
    if not secret:
        raise RuntimeError("PAYMENT_LINK_SECRET (or NOWPAYMENTS_IPN_SECRET) is not configured")

    payload = str(int(payment_db_id)).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest().encode("utf-8")
    raw = payload + b"." + sig
    return base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")


def parse_nowpayments_pay_token(settings: Settings, token: str) -> int:
    secret = _get_payment_link_secret(settings)
    if not secret:
        raise web.HTTPServiceUnavailable(text="payment_link_secret_not_configured")

    try:
        padded = token + "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("utf-8"))
        payment_id_raw, sig_raw = raw.split(b".", 1)
        payment_db_id = int(payment_id_raw.decode("utf-8"))
    except Exception:
        raise web.HTTPBadRequest(text="invalid_token")

    expected_sig = hmac.new(
        secret.encode("utf-8"),
        str(payment_db_id).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().encode("utf-8")

    if not hmac.compare_digest(sig_raw, expected_sig):
        raise web.HTTPForbidden(text="invalid_signature")

    return payment_db_id


def _escape(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


async def nowpayments_pay_page_route(request: web.Request) -> web.Response:
    settings: Settings = request.app["settings"]
    async_session_factory = request.app["async_session_factory"]

    token = request.match_info.get("token", "")
    payment_db_id = parse_nowpayments_pay_token(settings, token)

    async with async_session_factory() as session:
        payment = await payment_dal.get_payment_by_db_id(session, payment_db_id)

    if not payment:
        raise web.HTTPNotFound(text="payment_not_found")

    # Only show for nowpayments
    if getattr(payment, "provider", None) != "nowpayments":
        raise web.HTTPNotFound(text="payment_not_nowpayments")

    pay_address = getattr(payment, "nowpayments_pay_address", None)
    pay_amount = getattr(payment, "nowpayments_pay_amount", None)
    pay_currency = getattr(payment, "nowpayments_pay_currency", None)
    valid_until = getattr(payment, "nowpayments_valid_until", None)

    if not (pay_address and pay_amount and pay_currency):
        raise web.HTTPServiceUnavailable(text="payment_details_not_ready")

    # Expiry
    expired = False
    if isinstance(valid_until, datetime):
        try:
            expired = datetime.now(timezone.utc) > valid_until.astimezone(timezone.utc)
        except Exception:
            expired = False

    title = "Payment" if not expired else "Payment (expired)"
    amount_str = f"{pay_amount:.8f}" if isinstance(pay_amount, (int, float)) else str(pay_amount)

    # BIP21-like URI works for many wallets; for non-btc it is still useful as a QR payload.
    qr_payload = f"bitcoin:{pay_address}?amount={amount_str}" if str(pay_currency).lower() == "btc" else f"{pay_address}"
    expired_banner = ""
    if expired:
        expired_banner = '<div class="row warn"><b>Expired:</b> this invoice is past valid_until. Create a new payment.</div>'

    # NOTE: Avoid embedding JS braces in f-strings. We build the HTML body as a plain
    # string with placeholders, then inject dynamic values via `.format()`.
    # Python `.format()` treats single `{` / `}` as formatting braces.
    # For CSS blocks we must escape them as `{{` and `}}`.
    share_url = ""
    try:
        # Prefer externally visible base URL if configured
        base = getattr(settings, "payment_base_url", None) or getattr(settings, "PAYMENT_BASE_URL", None)
        if base:
            share_url = f"{str(base).rstrip('/')}/pay/nowpayments/{token}"
        else:
            share_url = str(request.url)
    except Exception:
        share_url = ""

    # Use Template to avoid `{}` escaping hell in CSS/JS.
    html_template = Template("""<!doctype html>
<html lang=\"en\">
<head>
  <meta charset=\"utf-8\" />
  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
  <title>$title</title>
  <style>
    body { font-family: system-ui, -apple-system, Segoe UI, Roboto, Arial, sans-serif; background:#0b1220; color:#e5e7eb; margin:0; }
    .wrap { max-width: 560px; margin: 0 auto; padding: 24px; }
    .card { background:#111827; border:1px solid #243042; border-radius:14px; padding:18px; }
    .muted { color:#9ca3af; font-size: 14px; }
    .addr { word-break: break-all; background:#0b1220; border:1px solid #243042; padding:10px; border-radius:10px; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }
    button { width:100%; padding:12px 14px; border-radius:10px; border:0; background:#22c55e; color:#052e16; font-weight:700; font-size:16px; cursor:pointer; }
    button.secondary { background:#334155; color:#e5e7eb; margin-top:10px; }
    .warn { color:#fca5a5; }
    .row { margin-top: 12px; }
  </style>
</head>
<body>
  <div class=\"wrap\">
    <h2>NOWPayments</h2>
    <div class=\"card\">
      <div class=\"muted\">Send exactly</div>
      <div style=\"font-size:28px; font-weight:800;\">$amount $currency</div>
      <div class=\"row muted\">To address</div>
      <div class=\"addr\" id=\"addr\">$address</div>
      <div class=\"row\">
        <button onclick=\"copyAddr()\">Copy address</button>
        <button class=\"secondary\" onclick=\"copyAmount()\">Copy amount</button>
      </div>
      <div class=\"row muted\">QR (wallet scan)</div>
      <img alt=\"QR\" style=\"width: 220px; height: 220px; background:#fff; border-radius:12px;\" src=\"https://api.qrserver.com/v1/create-qr-code/?size=220x220&data=$qr\" />
      $expired_banner
    </div>
    <div class=\"row\">
      <button class=\"secondary\" onclick=\"copyLink()\">Copy payment link</button>
    </div>
    <div class=\"row muted\">Payment link</div>
    <div class=\"addr\" id=\"plink\">$share_url</div>
    <p class=\"muted\">After payment, we will activate automatically once NOWPayments sends confirmation.</p>
  </div>
  <script>
    function copyAddr() {
      var t = document.getElementById('addr').innerText;
      navigator.clipboard.writeText(t).then(function(){ alert('Copied'); });
    }
    function copyAmount() {
      navigator.clipboard.writeText('$amount').then(function(){ alert('Copied'); });
    }
    function copyLink() {
      var t = document.getElementById('plink').innerText;
      navigator.clipboard.writeText(t).then(function(){ alert('Copied'); });
    }
  </script>
</body>
</html>""")

    html = html_template.safe_substitute(
        title=_escape(title),
        amount=_escape(amount_str),
        currency=_escape(str(pay_currency).upper()),
        address=_escape(str(pay_address)),
        qr=quote(qr_payload),
        expired_banner=expired_banner,
        share_url=_escape(share_url),
    )

    return web.Response(text=html, content_type="text/html")
