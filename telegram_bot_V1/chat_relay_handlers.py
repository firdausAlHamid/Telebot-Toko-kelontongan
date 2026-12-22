"""
chat_relay_handlers.py — Customer <-> Cashier Live Chat Relay via Telegram Bot
=============================================================================
Allows customers to chat directly with active cashiers (and store owner)
through the store's Telegram bot, without exposing private usernames/numbers.
"""

from __future__ import annotations

import html
import logging
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.ext import ContextTypes

from store_mode import real_store_id, store_team
from auth import get_tenant_id, is_kasir, is_owner
from config import DEV_TELEGRAM_IDS, OWNER_TELEGRAM_ID
from database import BotUser, ChatRelayMessage, CustomerChatSession, SessionLocal, Tenant
from menu_helpers import get_miniapp_urls

logger = logging.getLogger(__name__)


def get_store_staff_ids(db, tenant_id: int | None, fallback_user_id: int | None = None) -> list[int]:
    """Return active Telegram IDs of cashiers/owners for a tenant, with safe single-device fallbacks."""
    base_q = db.query(BotUser).filter(
        BotUser.is_active == True,  # noqa: E712
        BotUser.role.in_(["kasir", "owner"]),
        BotUser.telegram_id > 0,
    )
    ids = [
        int(u.telegram_id)
        for u in (base_q.filter(BotUser.tenant_id.in_(store_team(tenant_id))).all() if tenant_id is not None else base_q.all())
        if u.telegram_id
    ]

    if not ids and tenant_id is not None:
        t = db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if t and t.owner_id and int(t.owner_id) > 0:
            ids.append(int(t.owner_id))

    if not ids:
        ids = [int(u.telegram_id) for u in base_q.all() if u.telegram_id]

    if not ids and OWNER_TELEGRAM_ID and OWNER_TELEGRAM_ID > 0:
        ids.append(int(OWNER_TELEGRAM_ID))

    if not ids and fallback_user_id and fallback_user_id > 0:
        ids.append(int(fallback_user_id))

    if not ids and DEV_TELEGRAM_IDS:
        ids.extend(int(x) for x in DEV_TELEGRAM_IDS if x and int(x) > 0)

    # Deduplicate while preserving order
    return list(dict.fromkeys(ids))


def set_customer_chat_session(customer_id: int, tenant_id: int | None, active: bool = True) -> int | None:
    """Create/update a customer's active chat relay session and return resolved tenant_id."""
    db = SessionLocal()
    try:
        resolved_tid = tenant_id
        if resolved_tid is None:
            first_t = db.query(Tenant).filter(Tenant.is_active == True).order_by(Tenant.id).first()  # noqa: E712
            resolved_tid = real_store_id(first_t.id) if first_t else 2

        sess = db.query(CustomerChatSession).filter(
            CustomerChatSession.customer_telegram_id == customer_id
        ).first()
        if not sess:
            sess = CustomerChatSession(
                customer_telegram_id=customer_id,
                tenant_id=resolved_tid,
                is_active=active,
            )
            db.add(sess)
        else:
            if tenant_id is not None:
                sess.tenant_id = resolved_tid
            sess.is_active = active
            sess.updated_at = datetime.now()
        db.commit()
        return sess.tenant_id
    finally:
        db.close()


def get_customer_chat_session(customer_id: int) -> CustomerChatSession | None:
    db = SessionLocal()
    try:
        return db.query(CustomerChatSession).filter(
            CustomerChatSession.customer_telegram_id == customer_id,
            CustomerChatSession.is_active == True,  # noqa: E712
        ).first()
    finally:
        db.close()


def _resolve_store_name(db, tenant_id: int | None) -> str:
    if tenant_id:
        t = db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if t and t.store_name:
            return t.store_name
    return "Toko Kelontong"


async def start_customer_chat_mode(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    tenant_id: int | None = None,
    edit_message: bool = False,
):
    """Enter customer-to-cashier chat mode."""
    tg_user = update.effective_user
    user_id = tg_user.id
    resolved_tid = tenant_id if tenant_id is not None else get_tenant_id(user_id)
    if not is_kasir(user_id):
        resolved_tid = real_store_id(resolved_tid)  # tombol di pesan lama masih membawa toko Simulasi
    resolved_tid = set_customer_chat_session(user_id, resolved_tid, active=True)

    db = SessionLocal()
    store_name = _resolve_store_name(db, resolved_tid)
    staff_ids = get_store_staff_ids(db, resolved_tid, fallback_user_id=user_id)
    db.close()

    staff_info = (
        f"({len(staff_ids)} kasir/admin toko siap membalas)"
        if staff_ids
        else "(Pesan akan diteruskan ke admin toko)"
    )
    text = (
        f"💬 <b>Chat dengan Kasir — {html.escape(str(store_name))}</b>\n"
        f"<i>{html.escape(staff_info)}</i>\n\n"
        f"Silakan ketik pertanyaan Anda (cek stok, tanya harga, konfirmasi antar, atau kirim foto bukti bayar).\n"
        f"Pesan Anda akan langsung diteruskan ke kasir toko."
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("❌ Akhiri Chat", callback_data="chat_end")],
        [InlineKeyboardButton("⬅️ Menu Utama", callback_data="main_menu")],
    ])

    if edit_message and update.callback_query:
        await update.callback_query.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
    elif update.effective_message:
        await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=kb)


async def cmd_chat_kasir(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/chat command entry point for customers."""
    await start_customer_chat_mode(update, context, tenant_id=None, edit_message=False)


async def handle_chat_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle chat_* inline buttons for both customers and staff."""
    query = update.callback_query
    data = query.data or ""
    user_id = update.effective_user.id
    await query.answer()

    if data == "chat_start" or data.startswith("chat_start_"):
        tid = None
        if data.startswith("chat_start_"):
            try:
                tid = int(data.split("_")[-1])
            except ValueError:
                tid = None
        await start_customer_chat_mode(update, context, tenant_id=tid, edit_message=True)
        return

    if data == "chat_end":
        set_customer_chat_session(user_id, None, active=False)
        context.user_data.pop("chat_reply_target", None)
        urls = get_miniapp_urls()
        await query.edit_message_text(
            "✅ Sesi chat dengan kasir selesai.\nAnda dapat kembali menggunakan menu di bawah kapan saja.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🛍️ Buka Toko", web_app=WebAppInfo(url=urls["store"]))],
                [InlineKeyboardButton("💬 Chat Kasir Lagi", callback_data="chat_start")],
            ]),
        )
        return

    if data == "chat_reply_done":
        context.user_data.pop("chat_reply_target", None)
        await query.edit_message_text("✅ Mode balas pelanggan ditutup. Anda kembali ke menu normal.")
        return

    if data.startswith("chat_reply_"):
        # Format: chat_reply_<customer_tg_id>_<tenant_id>
        parts = data.split("_")
        if len(parts) >= 4:
            try:
                cust_id = int(parts[2])
                tid = int(parts[3])
            except ValueError:
                return
            if tid not in store_team(get_tenant_id(update.effective_user.id)):
                return
            db = SessionLocal()
            try:
                last_cust = (
                    db.query(ChatRelayMessage)
                    .filter(ChatRelayMessage.customer_telegram_id == cust_id)
                    .order_by(ChatRelayMessage.id.desc())
                    .first()
                )
                bot_u = db.query(BotUser).filter(BotUser.telegram_id == cust_id).first()
                cust_label = (
                    (last_cust.customer_name if last_cust and last_cust.customer_name else None)
                    or (bot_u.full_name if bot_u and bot_u.full_name else None)
                    or (f"@{bot_u.telegram_username}" if bot_u and bot_u.telegram_username else None)
                    or f"Pelanggan #{cust_id}"
                )
            finally:
                db.close()

            context.user_data["chat_reply_target"] = {
                "customer_id": cust_id,
                "tenant_id": tid,
                "customer_name": cust_label,
            }
            await query.message.reply_text(
                f"✍️ <b>Mode Balas Aktif — {html.escape(cust_label)}</b>\n"
                f"Ketik balasan Anda (bisa kirim beberapa pesan berturut-turut). Klik tombol di bawah jika sudah selesai.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Selesai Balas", callback_data="chat_reply_done")
                ]]),
            )

async def _forward_customer_to_staff(
    bot,
    customer_id: int,
    customer_name: str,
    customer_username: str | None,
    tenant_id: int | None,
    text_body: str | None = None,
    photo_file_id: str | None = None,
) -> int:
    """Relay a customer's message/photo to all active cashiers/owner of the tenant."""
    db = SessionLocal()
    try:
        store_name = _resolve_store_name(db, tenant_id)
        staff_ids = get_store_staff_ids(db, tenant_id, fallback_user_id=customer_id)
        if not staff_ids:
            return 0

        uname_str = f"@{customer_username}" if customer_username else f"ID {customer_id}"
        header = (
            f"💬 <b>Pesan Pelanggan — {html.escape(str(store_name))}</b>\n"
            f"👤 <b>{html.escape(str(customer_name or 'Pelanggan'))}</b> ({html.escape(uname_str)})\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
        )
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "💬 Balas Pelanggan",
                callback_data=f"chat_reply_{customer_id}_{tenant_id or 0}"
            )
        ]])

        db.query(ChatRelayMessage).filter(
            ChatRelayMessage.tenant_id == tenant_id,
            ChatRelayMessage.customer_telegram_id == customer_id,
            ChatRelayMessage.sender_role == "staff",
            ChatRelayMessage.is_read == False,  # noqa: E712
        ).update({"is_read": True}, synchronize_session=False)

        sent_count = 0
        for staff_id in staff_ids:
            try:
                if photo_file_id:
                    caption = header + html.escape(text_body or "(Mengirim foto)") + "\n\n<i>Reply pesan ini atau klik Balas Pelanggan.</i>"
                    sent = await bot.send_photo(
                        chat_id=staff_id,
                        photo=photo_file_id,
                        caption=caption[:1024],
                        parse_mode="HTML",
                        reply_markup=kb,
                    )
                else:
                    full_msg = header + html.escape(text_body or "-") + "\n\n<i>Reply pesan ini atau klik Balas Pelanggan.</i>"
                    sent = await bot.send_message(
                        chat_id=staff_id,
                        text=full_msg,
                        parse_mode="HTML",
                        reply_markup=kb,
                    )

                db.add(ChatRelayMessage(
                    tenant_id=tenant_id,
                    customer_telegram_id=customer_id,
                    customer_name=customer_name,
                    customer_username=customer_username,
                    sender_role="customer",
                    staff_telegram_id=staff_id,
                    target_chat_id=staff_id,
                    telegram_message_id=sent.message_id,
                    message_text=text_body or "[Foto]",
                    is_read=False,
                ))
                sent_count += 1
            except Exception as exc:
                logger.warning(f"Failed relaying customer msg to staff={staff_id}: {exc}")

        db.commit()
        return sent_count
    finally:
        db.close()


async def _forward_staff_reply_to_customer(
    bot,
    staff_id: int,
    staff_name: str,
    customer_id: int,
    tenant_id: int | None,
    text_body: str | None = None,
    photo_file_id: str | None = None,
) -> bool:
    """Relay a cashier/owner's reply back to the customer."""
    db = SessionLocal()
    try:
        store_name = _resolve_store_name(db, tenant_id)
        header = (
            f"🏪 <b>Balasan Kasir — {html.escape(str(store_name))}</b>\n"
            f"👤 <b>{html.escape(str(staff_name or 'Kasir'))}</b>:\n"
        )
        urls = get_miniapp_urls()
        store_url = str(urls.get("store") or "")
        row1 = [InlineKeyboardButton("💬 Balas Kasir", callback_data=f"chat_start_{tenant_id or 0}")]
        if store_url.startswith("https://"):
            row1.append(InlineKeyboardButton("🛍️ Buka Toko", web_app=WebAppInfo(url=store_url)))
        kb = InlineKeyboardMarkup([
            row1,
            [InlineKeyboardButton("❌ Akhiri Chat", callback_data="chat_end")],
        ])

        if photo_file_id:
            sent = await bot.send_photo(
                chat_id=customer_id,
                photo=photo_file_id,
                caption=(header + html.escape(text_body or ""))[:1024],
                parse_mode="HTML",
                reply_markup=kb,
            )
        else:
            sent = await bot.send_message(
                chat_id=customer_id,
                text=header + html.escape(text_body or "-"),
                parse_mode="HTML",
                reply_markup=kb,
            )

        db.query(ChatRelayMessage).filter(
            ChatRelayMessage.tenant_id == tenant_id,
            ChatRelayMessage.customer_telegram_id == customer_id,
            ChatRelayMessage.sender_role == "customer",
            ChatRelayMessage.is_read == False,  # noqa: E712
        ).update({"is_read": True}, synchronize_session=False)

        prev_cust = (
            db.query(ChatRelayMessage)
            .filter(
                ChatRelayMessage.customer_telegram_id == customer_id,
                ChatRelayMessage.customer_name.isnot(None),
            )
            .order_by(ChatRelayMessage.id.desc())
            .first()
        )
        db.add(ChatRelayMessage(
            tenant_id=tenant_id,
            customer_telegram_id=customer_id,
            customer_name=prev_cust.customer_name if prev_cust else None,
            customer_username=prev_cust.customer_username if prev_cust else None,
            sender_role="staff",
            staff_telegram_id=staff_id,
            target_chat_id=customer_id,
            telegram_message_id=sent.message_id,
            message_text=text_body or "[Foto]",
            is_read=False,
        ))
        db.commit()
        return True
    except Exception as exc:
        logger.warning(f"Failed relaying staff reply to customer={customer_id}: {exc}")
        return False
    finally:
        db.close()


async def handle_chat_relay_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    Route incoming text/photo messages for Customer <-> Cashier chat relay.
    Returns True if the message was handled as part of a chat relay.
    """
    msg = update.effective_message
    tg_user = update.effective_user
    if not msg or not tg_user:
        return False

    user_id = tg_user.id
    text_body = (msg.text or msg.caption or "").strip()
    photo_file_id = msg.photo[-1].file_id if msg.photo else None

    if text_body.lower() in ("/batalchat", "/selesaichat"):
        set_customer_chat_session(user_id, None, active=False)
        context.user_data.pop("chat_reply_target", None)
        await msg.reply_text("✅ Mode chat kasir ditutup.")
        return True

    # 1. Check if user is replying directly to a relayed message
    reply_msg = msg.reply_to_message
    if reply_msg:
        db = SessionLocal()
        relay = db.query(ChatRelayMessage).filter(
            ChatRelayMessage.target_chat_id == user_id,
            ChatRelayMessage.telegram_message_id == reply_msg.message_id,
        ).first()
        db.close()

        if relay:
            if relay.sender_role == "customer" and (
                is_kasir(user_id) or is_owner(user_id) or relay.target_chat_id == user_id
            ):
                ok = await _forward_staff_reply_to_customer(
                    context.bot,
                    staff_id=user_id,
                    staff_name=tg_user.full_name or tg_user.first_name or "Kasir",
                    customer_id=relay.customer_telegram_id,
                    tenant_id=relay.tenant_id,
                    text_body=text_body,
                    photo_file_id=photo_file_id,
                )
                await msg.reply_text(
                    f"✅ Balasan terkirim ke <b>{html.escape(str(relay.customer_name or 'Pelanggan'))}</b>." if ok else "❌ Gagal mengirim balasan ke pelanggan.",
                    parse_mode="HTML",
                )
                return True

            if relay.sender_role == "staff":
                set_customer_chat_session(user_id, relay.tenant_id, active=True)
                sent_cnt = await _forward_customer_to_staff(
                    context.bot,
                    customer_id=user_id,
                    customer_name=tg_user.full_name or tg_user.first_name or "Pelanggan",
                    customer_username=tg_user.username,
                    tenant_id=relay.tenant_id,
                    text_body=text_body,
                    photo_file_id=photo_file_id,
                )
                await msg.reply_text(
                    "✅ Balasan Anda sudah diteruskan ke kasir." if sent_cnt else "⚠️ Belum ada kasir yang aktif menerima pesan.",
                )
                return True

    # 2. Check if staff tapped "Balas Pelanggan" inline button (stays active until Selesai Balas / /batalchat)
    reply_target = context.user_data.get("chat_reply_target")
    if reply_target:
        cust_id = reply_target.get("customer_id")
        tid = reply_target.get("tenant_id")
        cust_label = reply_target.get("customer_name") or f"Pelanggan #{cust_id}"
        ok = await _forward_staff_reply_to_customer(
            context.bot,
            staff_id=user_id,
            staff_name=tg_user.full_name or tg_user.first_name or "Kasir",
            customer_id=cust_id,
            tenant_id=tid,
            text_body=text_body,
            photo_file_id=photo_file_id,
        )
        await msg.reply_text(
            f"✅ Terkirim ke <b>{html.escape(str(cust_label))}</b>. Lanjut ketik balasan atau klik tombol selesai."
            if ok
            else "❌ Gagal mengirim balasan ke pelanggan.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Selesai Balas", callback_data="chat_reply_done")
            ]]),
        )
        return True

    # 3. Check if customer has an active chat session
    if not (is_kasir(user_id) or is_owner(user_id)):
        sess = get_customer_chat_session(user_id)
        if sess and sess.is_active:
            sent_cnt = await _forward_customer_to_staff(
                context.bot,
                customer_id=user_id,
                customer_name=tg_user.full_name or tg_user.first_name or "Pelanggan",
                customer_username=tg_user.username,
                tenant_id=real_store_id(sess.tenant_id),
                text_body=text_body,
                photo_file_id=photo_file_id,
            )
            await msg.reply_text(
                "✅ Pesan diteruskan ke kasir. Mohon tunggu balasan di sini."
                if sent_cnt
                else "⚠️ Saat ini belum ada kasir terdaftar di toko ini.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("❌ Akhiri Chat", callback_data="chat_end")
                ]]),
            )
            return True

    return False
