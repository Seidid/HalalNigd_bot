"""Adama Bites: Telegram bot + FastAPI server with Chapa test checkout."""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from html import escape
from urllib.parse import urlencode, urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from telegram import KeyboardButton, ReplyKeyboardMarkup, Update, WebAppInfo
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # request URLs contain the bot token
log = logging.getLogger("adama-bites")

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
MINI_APP_URL = os.environ["MINI_APP_URL"]
CHAPA_KEY = os.environ["CHAPA_TEST_SECRET_KEY"]
CHAPA_WEBHOOK_SECRET = os.environ["CHAPA_WEBHOOK_SECRET"]
BASE_URL = (os.getenv("WEBHOOK_URL") or os.environ["RENDER_EXTERNAL_URL"]).rstrip("/")
CHAPA_API = "https://api.chapa.co/v1/transaction"
TELEGRAM_SECRET = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()

if not CHAPA_KEY.startswith("CHASECK_TEST"):
    raise SystemExit("CHAPA_TEST_SECRET_KEY must be a test key (CHASECK_TEST...)")

# Source of truth for prices. Keep the IDs in sync with ITEMS in index.html.
MENU = {
    "berbere-burger": ("Berbere Beef Burger", 320),
    "ayib-burger": ("Chicken Ayib Burger", 350),
    "sambusa": ("Lentil Sambusa (3)", 90),
    "firfir": ("Chechebsa", 180),
    "buna": ("Jebena Buna", 40),
    "spris": ("Spris Juice", 130),
}
PAYMENTS = {"chapa": "Chapa (telebirr/CBE)", "cod_manual": "Pay on Delivery / Manual Receipt"}

# In memory only: lost whenever the service restarts or sleeps.
pending: dict[str, str] = {}  # tx_ref -> order JSON
paid: set[str] = set()
paid_lock = asyncio.Lock()


def parse_order(raw: str) -> dict:
    """Validate an order and price it from MENU. Raises ValueError."""
    data = json.loads(raw)
    try:
        lines, seen = [], set()
        for item in data["items"]:
            item_id, qty = item["id"], item["qty"]
            if item_id in seen or type(qty) is not int or not 1 <= qty <= 20:
                raise ValueError("bad item or quantity")
            seen.add(item_id)
            name, price = MENU[item_id]
            lines.append((name, qty, qty * price))
        phone = str(data["phone"])
        area = " ".join(str(data["neighborhood"]).split())
        method = data["payment"]
        payment = PAYMENTS[method]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"malformed order: {exc!r}") from exc
    if not lines or not re.fullmatch(r"\+251[79]\d{8}", phone) or not 1 <= len(area) <= 80:
        raise ValueError("empty cart, bad phone or bad neighborhood")
    return {
        "lines": lines,
        "total": sum(line[2] for line in lines),
        "phone": phone,
        "area": area,
        "method": method,
        "payment": payment,
    }


def describe(order: dict) -> str:
    items = "\n".join(f"• {qty} × {escape(name)}: {cost} ETB" for name, qty, cost in order["lines"])
    return (
        f"{items}\n\n<b>Total: {order['total']} ETB</b>\n"
        f"Phone: {order['phone']}\nArea: {escape(order['area'])}\nPayment: {order['payment']}"
    )


def customer_link(user_id: int, name: str, username: str | None) -> str:
    handle = f"@{username}" if username else "no username"
    return f'<a href="tg://user?id={user_id}">{escape(name)}</a> ({escape(handle)})'


# ---- Signed launch token: tells the API which Telegram user opened the app ----
# (Telegram gives no initData to apps opened from a reply-keyboard button.)

def sign(payload: str) -> str:
    return hmac.new(BOT_TOKEN.encode(), f"launch:{payload}".encode(), hashlib.sha256).hexdigest()


def make_session(user_id: int) -> str:
    payload = f"{user_id}.{int(time.time()) + 30 * 86400}"
    return f"{payload}.{sign(payload)}"


def read_session(token: str) -> int:
    try:
        user_id, expires, signature = token.split(".")
        valid = hmac.compare_digest(signature.encode(), sign(f"{user_id}.{expires}").encode())
        if valid and int(expires) > time.time():
            return int(user_id)
    except ValueError:
        pass
    raise HTTPException(401, "Session expired. Send /start to the bot and open the menu again.")


# ---- Telegram handlers ----

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    separator = "&" if "?" in MINI_APP_URL else "?"
    url = MINI_APP_URL + separator + urlencode({"s": make_session(update.effective_user.id)})
    keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("Order Now 🍔", web_app=WebAppInfo(url=url))]], resize_keyboard=True
    )
    await update.effective_message.reply_text(
        "Selam! Welcome to Adama Bites 🍔☕\nTap “Order Now 🍔” below to see the menu.",
        reply_markup=keyboard,
    )


async def handle_cod_order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, user = update.effective_message, update.effective_user
    try:
        order = parse_order(message.web_app_data.data)
        if order["method"] != "cod_manual":
            raise ValueError("online payment sent through sendData")
    except ValueError as exc:
        log.warning("Rejected order from %s: %s", user.id, exc)
        await message.reply_text("Sorry, we couldn't read that order. Send /start and try again.")
        return

    order_id = f"AB-{user.id % 10000:04d}-{message.message_id}"
    try:
        await context.bot.send_message(
            ADMIN_ID,
            f"🔔 <b>New order {order_id}</b> (not paid)\n"
            f"Customer: {customer_link(user.id, user.full_name, user.username)}\n\n{describe(order)}",
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        log.exception("Could not forward order %s", order_id)
        await message.reply_text("Sorry, your order didn't reach the shop. Please try again shortly.")
        return
    await message.reply_text(
        f"✅ <b>Order {order_id} received</b>\n\n{describe(order)}", parse_mode=ParseMode.HTML
    )


bot_app = Application.builder().token(BOT_TOKEN).updater(None).build()
bot_app.add_handler(CommandHandler("start", start, filters=filters.ChatType.PRIVATE))
bot_app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, handle_cod_order))


# ---- Web server ----

@asynccontextmanager
async def lifespan(_: FastAPI):
    async with bot_app:
        await bot_app.start()
        await bot_app.bot.set_webhook(f"{BASE_URL}/telegram", secret_token=TELEGRAM_SECRET)
        yield
        await bot_app.stop()


api = FastAPI(lifespan=lifespan)
origin = urlsplit(MINI_APP_URL)
api.add_middleware(
    CORSMiddleware,
    allow_origins=[f"{origin.scheme}://{origin.netloc}"],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


@api.get("/health")
async def health():
    return {"ok": True}


@api.post("/telegram")
async def telegram_webhook(request: Request):
    header = request.headers.get("x-telegram-bot-api-secret-token", "")
    if not hmac.compare_digest(header.encode(), TELEGRAM_SECRET.encode()):
        raise HTTPException(403)
    await bot_app.update_queue.put(Update.de_json(await request.json(), bot_app.bot))
    return {"ok": True}


@api.post("/api/checkout")
async def checkout(request: Request):
    try:
        body = await request.json()
        user_id = read_session(str(body["session"]))
        data = body["order"]
        order = parse_order(json.dumps(data))
        if order["method"] != "chapa":
            raise ValueError("wrong payment method")
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "Invalid order. Check your details and try again.")

    tx_ref = f"AB-{user_id}-{secrets.token_hex(5)}"
    saved = json.dumps(
        {
            "items": [{"id": i["id"], "qty": i["qty"]} for i in data["items"]],
            "phone": order["phone"],
            "neighborhood": order["area"],
            "payment": "chapa",
        },
        separators=(",", ":"),
    )
    payload = {
        "amount": str(order["total"]),
        "currency": "ETB",
        "tx_ref": tx_ref,
        "phone_number": "0" + order["phone"][4:],  # Chapa wants 09XXXXXXXX / 07XXXXXXXX
        "callback_url": f"{BASE_URL}/chapa-callback",
        "return_url": f"https://t.me/{bot_app.bot.username}",
        "customization": {"title": "Adama Bites", "description": "Food order"},
        "meta": {"order": saved},  # travels with the payment in case we restart
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                f"{CHAPA_API}/initialize", json=payload, headers={"Authorization": f"Bearer {CHAPA_KEY}"}
            )
        result = response.json()
        if response.status_code != 200 or result.get("status") != "success":
            raise ValueError(result.get("message"))
        url = result["data"]["checkout_url"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.error("Chapa initialize failed for %s: %s", tx_ref, exc)
        raise HTTPException(502, "Could not start the payment. Please try again.")

    pending[tx_ref] = saved
    return {"checkout_url": url, "tx_ref": tx_ref}


async def confirm_payment(tx_ref: str) -> None:
    """Ask Chapa for the real status; alert the admin once if it succeeded."""
    match = re.fullmatch(r"AB-(\d+)-[0-9a-f]{10}", tx_ref)
    if not match:
        return  # not one of our transactions

    async with paid_lock:
        if tx_ref in paid:
            return
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.get(
                    f"{CHAPA_API}/verify/{tx_ref}", headers={"Authorization": f"Bearer {CHAPA_KEY}"}
                )
            result = response.json()
            data = result["data"]
            confirmed = (
                response.status_code == 200
                and result["status"] == "success"
                and data["status"] == "success"
                and data["tx_ref"] == tx_ref
                and data["currency"] == "ETB"
                and data["mode"] == "test"
            )
            amount = float(data["amount"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            log.error("Could not verify %s: %s", tx_ref, exc)
            raise HTTPException(502, "verification failed")  # non-200 makes Chapa retry
        if not confirmed:
            raise HTTPException(502, "payment not confirmed")

        order = None
        try:
            meta = data.get("meta") or {}
            order = parse_order(pending.get(tx_ref) or meta["order"])
        except (ValueError, KeyError, TypeError):
            log.warning("No order details for %s", tx_ref)
        if order and amount < order["total"]:
            log.error("Amount mismatch for %s: %s < %s", tx_ref, amount, order["total"])
            return

        user_id = int(match[1])
        try:
            chat = await bot_app.bot.get_chat(user_id)
            customer = customer_link(user_id, chat.full_name or "Customer", chat.username)
        except TelegramError:
            customer = customer_link(user_id, "Customer", None)
        details = describe(order) if order else (
            f"<b>Amount: {amount:g} ETB</b>\nItems and address unavailable, please contact the customer."
        )
        try:
            await bot_app.bot.send_message(
                ADMIN_ID,
                f"<b>PAID ✅</b> (test) {tx_ref}\nCustomer: {customer}\n\n{details}",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            log.exception("Could not alert admin about %s", tx_ref)
            raise HTTPException(502, "alert failed")
        paid.add(tx_ref)
        pending.pop(tx_ref, None)

    try:
        await bot_app.bot.send_message(user_id, f"✅ Payment received for order {tx_ref}. Thank you!")
    except TelegramError:
        log.warning("Could not message customer for %s", tx_ref)


@api.post("/chapa-webhook")
async def chapa_webhook(request: Request):
    raw = await request.body()
    key = CHAPA_WEBHOOK_SECRET.encode()
    # x-chapa-signature signs the payload; chapa-signature signs the secret itself.
    valid = any(
        hmac.compare_digest(
            request.headers.get(header, "").encode(),
            hmac.new(key, message, hashlib.sha256).hexdigest().encode(),
        )
        for header, message in (("x-chapa-signature", raw), ("chapa-signature", key))
    )
    if not valid:
        raise HTTPException(401, "bad signature")
    try:
        event = json.loads(raw)
        if event.get("event") == "charge.success":
            await confirm_payment(str(event["tx_ref"]))
    except (ValueError, KeyError, AttributeError):
        raise HTTPException(400, "bad payload")
    return {"ok": True}


@api.get("/chapa-callback")
async def chapa_callback(trx_ref: str = ""):
    """Backup trigger. Its input is untrusted, so it goes through the same verification."""
    await confirm_payment(trx_ref)
    return {"ok": True}


if __name__ == "__main__":
    uvicorn.run(api, host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
