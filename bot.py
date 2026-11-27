import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from telethon import TelegramClient
from telethon.errors import (
    AuthKeyUnregisteredError,
    FloodWaitError,
    FreshResetAuthorisationForbiddenError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession
from telethon.tl.functions.account import GetAuthorizationsRequest, ResetAuthorizationRequest
from telethon.tl.functions.auth import ResetAuthorizationsRequest as ResetAllAuthorizationsRequest

from config import ADMIN_IDS, API_HASH, API_ID, BOT_TOKEN
from database import (
    delete_account,
    get_account,
    get_active_accounts,
    get_all_accounts,
    set_account_status,
    upsert_account,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("SessionHolderBot")

PAGE_SIZE = 8
ACTIVE_CLIENTS: dict[str, TelegramClient] = {}


def ui_box(title: str, body: str, footer: str | None = None) -> str:
    parts = [
        f"✨ <b>{title}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        body,
    ]
    if footer:
        parts.extend(["━━━━━━━━━━━━━━━━━━━━", f"<i>{footer}</i>"])
    else:
        parts.append("━━━━━━━━━━━━━━━━━━━━")
    return "\n".join(parts)


class AddAccountFSM(StatesGroup):
    waiting_phone = State()
    waiting_otp = State()
    waiting_password = State()


class AdminOnlyMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[Message | CallbackQuery, dict[str, Any]], Awaitable[Any]],
        event: Message | CallbackQuery,
        data: dict[str, Any],
    ) -> Any:
        user = event.from_user
        uid = user.id if user else None
        if not uid or uid not in ADMIN_IDS:
            logger.warning(f"Unauthorized access attempt by user_id={uid}")
            text = "Bot is not allowed to normal user."
            if isinstance(event, Message):
                await event.answer(text)
            elif isinstance(event, CallbackQuery):
                await event.answer(text, show_alert=True)
            return None
        return await handler(event, data)


async def safe_edit(
    message: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = "HTML",
) -> None:
    try:
        await message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
    except TelegramBadRequest as e:
        if "message is not modified" in str(e).lower():
            return
        raise


async def safe_send(
    message: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = "HTML",
) -> Message:
    return await message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)


async def safe_answer_cb(
    callback: CallbackQuery,
    text: str | None = None,
    show_alert: bool = False,
) -> None:
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except TelegramBadRequest:
        pass


def start_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📊 Dashboard", callback_data="dashboard")]
        ]
    )


def dashboard_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Add Account", callback_data="add_acc")],
            [InlineKeyboardButton(text="🟢 Check Active Session", callback_data="check_active:0")],
            [InlineKeyboardButton(text="📩 Get Latest OTP", callback_data="list_otp:0")],
            [InlineKeyboardButton(text="🔑 Recover Account", callback_data="recover_list:0")],
            [InlineKeyboardButton(text="🚪 Logout Other Sessions", callback_data="logout_list:0")],
            [InlineKeyboardButton(text="🏠 Start Menu", callback_data="start_menu")],
        ]
    )


def paginated_accounts_kb(accounts: list[dict], page: int, prefix: str) -> InlineKeyboardMarkup:
    total = len(accounts)
    max_page = max(0, (total - 1) // PAGE_SIZE)
    page = max(0, min(page, max_page))
    chunk = accounts[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

    rows: list[list[InlineKeyboardButton]] = []
    for acc in chunk:
        phone = acc["phone"]
        rows.append([InlineKeyboardButton(text=f"📱 {phone}", callback_data=f"{prefix}:{phone}")])

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Prev", callback_data=f"page:{prefix}:{page - 1}"))
    if page < max_page:
        nav.append(InlineKeyboardButton(text="Next ➡️", callback_data=f"page:{prefix}:{page + 1}"))
    if nav:
        rows.append(nav)

    rows.append([InlineKeyboardButton(text="🔙 Back to Dashboard", callback_data="dashboard")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def account_panel_kb(phone: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📩 Check Latest OTP", callback_data=f"fetch_otp:{phone}")],
            [InlineKeyboardButton(text="🚪 Logout Other Sessions", callback_data=f"view_sessions:{phone}")],
            [InlineKeyboardButton(text="🗑 Delete Account", callback_data=f"del_acc:{phone}")],
            [InlineKeyboardButton(text="🔙 Back to Dashboard", callback_data="dashboard")],
        ]
    )


def format_pass_line(acc: dict) -> str:
    pw = acc.get("password")
    if pw:
        return f"🔐 <b>Pass =</b> <code>{pw}</code>"
    return "🔓 <b>Password not set</b>"


def extract_otp_code(text: str | None) -> str:
    if not text:
        return "Not found"
    match = re.search(r"\b(\d{5,6})\b", text)
    return match.group(1) if match else text.strip()


async def connect_session(session_str: str) -> TelegramClient:
    client = TelegramClient(StringSession(session_str), API_ID, API_HASH)
    await client.connect()
    return client


async def cleanup_login_client(state: FSMContext) -> None:
    data = await state.get_data()
    phone = data.get("pending_phone")
    if phone and phone in ACTIVE_CLIENTS:
        client = ACTIVE_CLIENTS.pop(phone)
        try:
            await client.disconnect()
        except Exception:
            pass


dp = Dispatcher()
dp.message.middleware(AdminOnlyMiddleware())
dp.callback_query.middleware(AdminOnlyMiddleware())


def build_start_text() -> str:
    all_accs = get_all_accounts()
    active_accs = [a for a in all_accs if a.get("status") == "active"]
    body = (
        "Check active session.\n\n"
        f"📦 <b>Total Saved:</b> <code>{len(all_accs)}</code>\n"
        f"🟢 <b>Active Sessions:</b> <code>{len(active_accs)}</code>"
    )
    return ui_box("SESSION HOLDER BOT", body, "Admin Control Ready")


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    logger.info(f"/start triggered by admin_id={message.from_user.id}")
    await safe_send(message, build_start_text(), reply_markup=start_kb())


@dp.callback_query(F.data == "start_menu")
async def start_menu_cb(callback: CallbackQuery, state: FSMContext) -> None:
    await cleanup_login_client(state)
    await state.clear()
    await safe_edit(callback.message, build_start_text(), reply_markup=start_kb())
    await safe_answer_cb(callback)


@dp.callback_query(F.data == "dashboard")
async def open_dashboard(callback: CallbackQuery, state: FSMContext) -> None:
    await cleanup_login_client(state)
    await state.clear()
    logger.info(f"Dashboard opened by admin_id={callback.from_user.id}")
    text = ui_box("CONTROL DASHBOARD", "Choose an option below to manage sessions and OTPs.")
    await safe_edit(callback.message, text, reply_markup=dashboard_kb())
    await safe_answer_cb(callback)


@dp.callback_query(F.data == "add_acc")
async def add_acc_start(callback: CallbackQuery, state: FSMContext) -> None:
    await cleanup_login_client(state)
    await state.clear()
    await state.set_state(AddAccountFSM.waiting_phone)
    logger.info(f"Add account flow started by admin_id={callback.from_user.id}")
    text = ui_box(
        "ADD ACCOUNT • STEP 1/3",
        "Enter the phone number with country code:\n<code>+919876543210</code>",
        "Send phone number in chat",
    )
    await safe_edit(callback.message, text)
    await safe_answer_cb(callback)


@dp.message(AddAccountFSM.waiting_phone)
async def add_acc_phone(message: Message, state: FSMContext) -> None:
    phone = (message.text or "").strip()
    if not phone.startswith("+") or not phone[1:].isdigit():
        await safe_send(
            message,
            ui_box(
                "INVALID NUMBER",
                "Please enter a valid number with country code.\nExample: <code>+919876543210</code>",
            ),
        )
        return

    logger.info(f"Sending OTP request to {phone}")
    client = TelegramClient(StringSession(), API_ID, API_HASH)
    await client.connect()
    try:
        sent = await client.send_code_request(phone)
    except FloodWaitError as e:
        await client.disconnect()
        logger.warning(f"FloodWait {e.seconds}s on {phone}")
        await safe_send(
            message,
            ui_box("FLOOD WAIT", f"Telegram limit hit on <code>{phone}</code>.\nWait <b>{e.seconds}s</b> and try again."),
            reply_markup=dashboard_kb(),
        )
        await state.clear()
        return
    except Exception as e:
        await client.disconnect()
        logger.error(f"OTP send failed for {phone}: {e}")
        await safe_send(
            message,
            ui_box("OTP FAILED", f"Could not send OTP to <code>{phone}</code>.\n<code>{e}</code>"),
            reply_markup=dashboard_kb(),
        )
        await state.clear()
        return

    ACTIVE_CLIENTS[phone] = client
    await state.update_data(pending_phone=phone, phone_code_hash=sent.phone_code_hash)
    await state.set_state(AddAccountFSM.waiting_otp)
    await safe_send(
        message,
        ui_box(
            "ADD ACCOUNT • STEP 2/3",
            f"📩 OTP dispatched to <code>{phone}</code>.\nEnter the login code below:",
            "Waiting for OTP",
        ),
    )


@dp.message(AddAccountFSM.waiting_otp)
async def add_acc_otp(message: Message, state: FSMContext) -> None:
    code = (message.text or "").strip().replace(" ", "")
    data = await state.get_data()
    phone = data.get("pending_phone")
    phone_code_hash = data.get("phone_code_hash")
    client = ACTIVE_CLIENTS.get(phone or "")

    if not client or not phone:
        await state.clear()
        await safe_send(
            message,
            ui_box("SESSION EXPIRED", "Login flow timed out. Open Dashboard to start again."),
            reply_markup=dashboard_kb(),
        )
        return

    try:
        await client.sign_in(phone=phone, code=code, phone_code_hash=phone_code_hash)
    except SessionPasswordNeededError:
        await state.set_state(AddAccountFSM.waiting_password)
        await safe_send(
            message,
            ui_box(
                "ADD ACCOUNT • STEP 3/3 (2FA)",
                f"🔐 Two-step password is enabled on <code>{phone}</code>.\nEnter the account password:",
                "Password will be saved with this number",
            ),
        )
        return
    except (PhoneCodeInvalidError, PhoneCodeExpiredError) as e:
        await safe_send(
            message,
            ui_box("INVALID / EXPIRED OTP", f"<code>{e.__class__.__name__}</code>\nPlease enter a valid OTP again:"),
        )
        return
    except FloodWaitError as e:
        await cleanup_login_client(state)
        await state.clear()
        await safe_send(
            message,
            ui_box("FLOOD WAIT", f"Wait <b>{e.seconds}s</b> before retrying <code>{phone}</code>."),
            reply_markup=dashboard_kb(),
        )
        return
    except Exception as e:
        await cleanup_login_client(state)
        await state.clear()
        logger.error(f"Sign-in failed for {phone}: {e}")
        await safe_send(
            message,
            ui_box("LOGIN ERROR", f"<code>{e}</code>"),
            reply_markup=dashboard_kb(),
        )
        return

    session_str = client.session.save()
    upsert_account(phone=phone, session_string=session_str, password=None)
    await cleanup_login_client(state)
    await state.clear()
    logger.info(f"Account saved without 2FA: {phone}")
    await safe_send(
        message,
        ui_box(
            "ACCOUNT SAVED",
            f"📱 <b>Number:</b> <code>{phone}</code>\n🔓 <b>Password not set</b>\n🟢 <b>Status:</b> Active session held",
        ),
        reply_markup=dashboard_kb(),
    )


@dp.message(AddAccountFSM.waiting_password)
async def add_acc_password(message: Message, state: FSMContext) -> None:
    password = (message.text or "").strip()
    data = await state.get_data()
    phone = data.get("pending_phone")
    client = ACTIVE_CLIENTS.get(phone or "")

    if not client or not phone:
        await state.clear()
        await safe_send(
            message,
            ui_box("SESSION EXPIRED", "Login flow timed out. Open Dashboard to start again."),
            reply_markup=dashboard_kb(),
        )
        return

    try:
        await client.sign_in(password=password)
    except PasswordHashInvalidError:
        await safe_send(
            message,
            ui_box("WRONG PASSWORD", "Incorrect 2FA password. Enter the right password:"),
        )
        return
    except Exception as e:
        await cleanup_login_client(state)
        await state.clear()
        logger.error(f"2FA login failed for {phone}: {e}")
        await safe_send(
            message,
            ui_box("2FA LOGIN ERROR", f"<code>{e}</code>"),
            reply_markup=dashboard_kb(),
        )
        return

    session_str = client.session.save()
    upsert_account(phone=phone, session_string=session_str, password=password)
    await cleanup_login_client(state)
    await state.clear()
    logger.info(f"Account saved with 2FA: {phone}")
    await safe_send(
        message,
        ui_box(
            "ACCOUNT SAVED",
            f"📱 <b>Number:</b> <code>{phone}</code>\n🔐 <b>Pass =</b> <code>{password}</code>\n🟢 <b>Status:</b> Active session held",
        ),
        reply_markup=dashboard_kb(),
    )


@dp.callback_query(F.data.startswith("check_active:"))
async def check_active_sessions(callback: CallbackQuery) -> None:
    page = int(callback.data.split(":")[1])
    accounts = get_all_accounts()
    if not accounts:
        await safe_edit(
            callback.message,
            ui_box("ACTIVE SESSIONS", "No accounts found in database yet."),
            reply_markup=dashboard_kb(),
        )
        await safe_answer_cb(callback)
        return

    logger.info(f"Checking active status for {len(accounts)} saved accounts...")
    await safe_edit(
        callback.message,
        ui_box("CHECKING SESSIONS", f"Verifying <b>{len(accounts)}</b> saved account(s)...", "Please wait"),
    )
    active_list: list[dict] = []

    for acc in accounts:
        phone = acc["phone"]
        client: TelegramClient | None = None
        try:
            client = await connect_session(acc["session_string"])
            authorized = await client.is_user_authorized()
            if authorized:
                set_account_status(phone, "active")
                acc["status"] = "active"
                active_list.append(acc)
            else:
                set_account_status(phone, "dead")
        except AuthKeyUnregisteredError:
            set_account_status(phone, "dead")
        except Exception as e:
            logger.warning(f"Session check issue on {phone}: {e}")
        finally:
            if client:
                await client.disconnect()

    logger.info(f"Active sessions found: {len(active_list)}/{len(accounts)}")
    body_lines = [f"🟢 <b>Active:</b> <code>{len(active_list)}</code> / <code>{len(accounts)}</code>\n"]
    if active_list:
        for idx, acc in enumerate(active_list, start=1):
            body_lines.append(f"<b>{idx}.</b> <code>{acc['phone']}</code>")
    else:
        body_lines.append("No active sessions right now.")

    await safe_edit(
        callback.message,
        ui_box("ACTIVE SESSIONS", "\n".join(body_lines), "Tap a number to open controls"),
        reply_markup=paginated_accounts_kb(active_list, page, "open_acc"),
    )
    await safe_answer_cb(callback)


@dp.callback_query(F.data.startswith("recover_list:"))
async def recover_list(callback: CallbackQuery) -> None:
    page = int(callback.data.split(":")[1])
    active_accs = get_active_accounts()
    if not active_accs:
        await safe_edit(
            callback.message,
            ui_box("RECOVER ACCOUNT", "No active sessions available to recover."),
            reply_markup=dashboard_kb(),
        )
        await safe_answer_cb(callback)
        return

    await safe_edit(
        callback.message,
        ui_box("RECOVER ACCOUNT", f"Active sessions: <b>{len(active_accs)}</b>\nSelect an account below:"),
        reply_markup=paginated_accounts_kb(active_accs, page, "recover_view"),
    )
    await safe_answer_cb(callback)


@dp.callback_query(F.data.startswith("recover_view:"))
async def recover_view(callback: CallbackQuery) -> None:
    phone = callback.data.split(":", 1)[1]
    acc = get_account(phone)
    if not acc:
        await safe_edit(
            callback.message,
            ui_box("NOT FOUND", f"Account <code>{phone}</code> was not found."),
            reply_markup=dashboard_kb(),
        )
        await safe_answer_cb(callback)
        return

    body = f"📱 <b>Number:</b> <code>{acc['phone']}</code>\n{format_pass_line(acc)}"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📩 Latest check latest OTP", callback_data=f"fetch_otp:{phone}")],
            [InlineKeyboardButton(text="🔙 Back to Dashboard", callback_data="dashboard")],
        ]
    )
    await safe_edit(callback.message, ui_box("ACCOUNT RECOVERY", body), reply_markup=kb)
    await safe_answer_cb(callback)


@dp.callback_query(F.data.startswith("list_otp:"))
async def list_otp(callback: CallbackQuery) -> None:
    page = int(callback.data.split(":")[1])
    active_accs = get_active_accounts()
    if not active_accs:
        await safe_edit(
            callback.message,
            ui_box("GET LATEST OTP", "No active sessions found."),
            reply_markup=dashboard_kb(),
        )
        await safe_answer_cb(callback)
        return

    await safe_edit(
        callback.message,
        ui_box("GET LATEST OTP", "Select an active session to fetch the latest OTP:"),
        reply_markup=paginated_accounts_kb(active_accs, page, "fetch_otp"),
    )
    await safe_answer_cb(callback)


@dp.callback_query(F.data.startswith("fetch_otp:"))
async def fetch_otp(callback: CallbackQuery) -> None:
    phone = callback.data.split(":", 1)[1]
    acc = get_account(phone)
    if not acc:
        await safe_edit(
            callback.message,
            ui_box("NOT FOUND", f"Account <code>{phone}</code> was not found."),
            reply_markup=dashboard_kb(),
        )
        await safe_answer_cb(callback)
        return

    logger.info(f"Checking OTP for {phone}")
    await safe_edit(callback.message, ui_box("CHECKING OTP", f"Fetching latest code for <code>{phone}</code>..."))
    client: TelegramClient | None = None
    try:
        client = await connect_session(acc["session_string"])
        if not await client.is_user_authorized():
            set_account_status(phone, "dead")
            await safe_edit(
                callback.message,
                ui_box(
                    "SESSION INACTIVE",
                    f"📱 <b>Number:</b> <code>{phone}</code>\n🔴 Session is no longer active.\n{format_pass_line(acc)}",
                ),
                reply_markup=account_panel_kb(phone),
            )
            await safe_answer_cb(callback)
            return

        messages = await client.get_messages(777000, limit=1)
        latest_msg = messages[0].message if messages else None
        otp_code = extract_otp_code(latest_msg)

        result = ui_box(
            "LATEST OTP",
            f"📱 <b>Number:</b> <code>{phone}</code>\n"
            f"🔢 <b>Latest OTP:</b> <code>{otp_code}</code>\n"
            f"{format_pass_line(acc)}",
        )
        await safe_edit(callback.message, result, reply_markup=account_panel_kb(phone))
    except AuthKeyUnregisteredError:
        set_account_status(phone, "dead")
        await safe_edit(
            callback.message,
            ui_box(
                "SESSION REVOKED",
                f"📱 <b>Number:</b> <code>{phone}</code>\n🔴 Session expired or logged out.\n{format_pass_line(acc)}",
            ),
            reply_markup=dashboard_kb(),
        )
    except FloodWaitError as e:
        await safe_edit(
            callback.message,
            ui_box("FLOOD WAIT", f"Wait <b>{e.seconds}s</b> before checking OTP for <code>{phone}</code>."),
            reply_markup=account_panel_kb(phone),
        )
    except Exception as e:
        logger.error(f"OTP fetch error for {phone}: {e}")
        await safe_edit(
            callback.message,
            ui_box("OTP ERROR", f"<code>{e}</code>"),
            reply_markup=account_panel_kb(phone),
        )
    finally:
        if client:
            await client.disconnect()
    await safe_answer_cb(callback)


@dp.callback_query(F.data.startswith("logout_list:"))
async def logout_list(callback: CallbackQuery) -> None:
    page = int(callback.data.split(":")[1])
    active_accs = get_active_accounts()
    if not active_accs:
        await safe_edit(
            callback.message,
            ui_box("LOGOUT OTHER SESSIONS", "No active sessions found."),
            reply_markup=dashboard_kb(),
        )
        await safe_answer_cb(callback)
        return

    await safe_edit(
        callback.message,
        ui_box("LOGOUT OTHER SESSIONS", "Select an account to view logged-in devices:"),
        reply_markup=paginated_accounts_kb(active_accs, page, "view_sessions"),
    )
    await safe_answer_cb(callback)


@dp.callback_query(F.data.startswith("view_sessions:"))
async def view_sessions(callback: CallbackQuery) -> None:
    phone = callback.data.split(":", 1)[1]
    acc = get_account(phone)
    if not acc:
        await safe_edit(
            callback.message,
            ui_box("NOT FOUND", f"Account <code>{phone}</code> was not found."),
            reply_markup=dashboard_kb(),
        )
        await safe_answer_cb(callback)
        return

    logger.info(f"Fetching active devices for {phone}")
    await safe_edit(
        callback.message,
        ui_box("LOADING DEVICES", f"Fetching logged-in sessions for <code>{phone}</code>..."),
    )

    client: TelegramClient | None = None
    try:
        client = await connect_session(acc["session_string"])
        res = await client(GetAuthorizationsRequest())
        auths = res.authorizations or []

        lines = [
            f"📱 <b>Number:</b> <code>{phone}</code>",
            f"🖥 <b>Total Sessions:</b> <code>{len(auths)}</code>\n",
        ]
        btn_rows: list[list[InlineKeyboardButton]] = []

        for idx, auth in enumerate(auths, start=1):
            cur_tag = " <b>(Current Session)</b>" if auth.current else ""
            device = auth.device_model or "Unknown Device"
            platform = auth.platform or ""
            app_name = auth.app_name or ""
            loc = auth.country or auth.ip or "Unknown"

            lines.append(
                f"<b>{idx}.</b> {device} ({platform}){cur_tag}\n"
                f"    App: {app_name} | Loc: <code>{loc}</code>"
            )

            if not auth.current:
                btn_rows.append([
                    InlineKeyboardButton(
                        text=f"❌ Terminate {idx}. {device[:18]}",
                        callback_data=f"kill_sess:{phone}:{auth.hash}",
                    )
                ])

        btn_rows.append([
            InlineKeyboardButton(text="🚪 Logout All Other Sessions", callback_data=f"do_logout:{phone}")
        ])
        btn_rows.append([
            InlineKeyboardButton(text="🔄 Refresh", callback_data=f"view_sessions:{phone}")
        ])
        btn_rows.append([
            InlineKeyboardButton(text="🔙 Back to Dashboard", callback_data="dashboard")
        ])

        await safe_edit(
            callback.message,
            ui_box("LOGGED-IN SESSIONS", "\n".join(lines)),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=btn_rows),
        )
    except Exception as e:
        logger.error(f"Failed to fetch sessions for {phone}: {e}")
        await safe_edit(
            callback.message,
            ui_box("SESSION ERROR", f"<code>{e}</code>"),
            reply_markup=account_panel_kb(phone),
        )
    finally:
        if client:
            await client.disconnect()
    await safe_answer_cb(callback)


@dp.callback_query(F.data.startswith("kill_sess:"))
async def kill_single_session(callback: CallbackQuery) -> None:
    parts = callback.data.split(":", 2)
    if len(parts) != 3:
        await safe_answer_cb(callback, "Invalid session data.", show_alert=True)
        return

    _, phone, sess_hash_str = parts
    acc = get_account(phone)
    if not acc:
        await safe_edit(
            callback.message,
            ui_box("NOT FOUND", f"Account <code>{phone}</code> was not found."),
            reply_markup=dashboard_kb(),
        )
        await safe_answer_cb(callback)
        return

    logger.info(f"Terminating session hash={sess_hash_str} on {phone}")
    client: TelegramClient | None = None
    try:
        client = await connect_session(acc["session_string"])
        await client(ResetAuthorizationRequest(hash=int(sess_hash_str)))
        await safe_answer_cb(callback, "Session terminated!", show_alert=False)
    except FreshResetAuthorisationForbiddenError:
        await safe_answer_cb(callback, "24-hour limit active on this new login.", show_alert=True)
        return
    except Exception as e:
        logger.error(f"Failed to terminate session on {phone}: {e}")
        await safe_answer_cb(callback, f"Error: {e}", show_alert=True)
        return
    finally:
        if client:
            await client.disconnect()

    callback.data = f"view_sessions:{phone}"
    await view_sessions(callback)


@dp.callback_query(F.data.startswith("do_logout:"))
async def do_logout(callback: CallbackQuery) -> None:
    phone = callback.data.split(":", 1)[1]
    acc = get_account(phone)
    if not acc:
        await safe_edit(
            callback.message,
            ui_box("NOT FOUND", f"Account <code>{phone}</code> was not found."),
            reply_markup=dashboard_kb(),
        )
        await safe_answer_cb(callback)
        return

    logger.info(f"Logging out other sessions for {phone}")
    await safe_edit(
        callback.message,
        ui_box("LOGGING OUT", f"Terminating other sessions for <code>{phone}</code>..."),
    )
    client: TelegramClient | None = None
    try:
        client = await connect_session(acc["session_string"])
        await client(ResetAllAuthorizationsRequest())
        await safe_edit(
            callback.message,
            ui_box(
                "SESSIONS CLEARED",
                f"📱 <b>Number:</b> <code>{phone}</code>\n✅ All other sessions logged out.\n🤖 Bot session kept active.",
            ),
            reply_markup=account_panel_kb(phone),
        )
    except FreshResetAuthorisationForbiddenError:
        added_at = acc.get("added_at")
        rem_text = "24 hours not completed yet."
        if isinstance(added_at, datetime):
            if added_at.tzinfo is None:
                added_at = added_at.replace(tzinfo=timezone.utc)
            elapsed = (datetime.now(timezone.utc) - added_at).total_seconds()
            rem = max(0, int(86400 - elapsed))
            hrs, rem = divmod(rem, 3600)
            mins = rem // 60
            rem_text = f"24-hour limit active. Try again in <b>{hrs}h {mins}m</b>."
        await safe_edit(
            callback.message,
            ui_box("24-HOUR COOLDOWN", f"📱 <b>Number:</b> <code>{phone}</code>\n⏳ {rem_text}"),
            reply_markup=account_panel_kb(phone),
        )
    except Exception as e:
        logger.error(f"Logout failed for {phone}: {e}")
        await safe_edit(
            callback.message,
            ui_box("LOGOUT FAILED", f"📱 <b>Number:</b> <code>{phone}</code>\n<code>{e}</code>"),
            reply_markup=account_panel_kb(phone),
        )
    finally:
        if client:
            await client.disconnect()
    await safe_answer_cb(callback)


@dp.callback_query(F.data.startswith("open_acc:"))
async def open_acc(callback: CallbackQuery) -> None:
    phone = callback.data.split(":", 1)[1]
    acc = get_account(phone)
    if not acc:
        await safe_edit(
            callback.message,
            ui_box("NOT FOUND", f"Account <code>{phone}</code> was not found."),
            reply_markup=dashboard_kb(),
        )
        await safe_answer_cb(callback)
        return
    status_badge = "🟢 Active" if acc.get("status") == "active" else "🔴 Dead"
    body = (
        f"📱 <b>Number:</b> <code>{acc['phone']}</code>\n"
        f"📡 <b>Status:</b> {status_badge}\n"
        f"{format_pass_line(acc)}"
    )
    await safe_edit(callback.message, ui_box("ACCOUNT PANEL", body), reply_markup=account_panel_kb(phone))
    await safe_answer_cb(callback)


@dp.callback_query(F.data.startswith("del_acc:"))
async def del_acc(callback: CallbackQuery) -> None:
    phone = callback.data.split(":", 1)[1]
    delete_account(phone)
    logger.info(f"Deleted account {phone}")
    await safe_edit(
        callback.message,
        ui_box("ACCOUNT REMOVED", f"🗑 Removed <code>{phone}</code> from database."),
        reply_markup=dashboard_kb(),
    )
    await safe_answer_cb(callback)


@dp.callback_query(F.data.startswith("page:"))
async def paginate_handler(callback: CallbackQuery) -> None:
    _, prefix, page_str = callback.data.split(":")
    page = int(page_str)
    accs = get_active_accounts()
    try:
        await callback.message.edit_reply_markup(
            reply_markup=paginated_accounts_kb(accs, page, prefix)
        )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise
    await safe_answer_cb(callback)


async def main() -> None:
    logger.info("Starting Session Holder Bot polling...")
    bot = Bot(token=BOT_TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())