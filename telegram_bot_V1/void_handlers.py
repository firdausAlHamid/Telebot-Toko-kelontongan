"""
void_handlers.py — Perintah /void: pemilik membatalkan transaksi hari ini dari bot.
"""

import logging
from datetime import date

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CommandHandler, CallbackQueryHandler, ContextTypes, ConversationHandler

from auth import require, get_tenant_id
from store_mode import store_team
from transaction_service import get_transaction_history, get_transaction_detail, void_transaction

logger = logging.getLogger(__name__)

VOID_LIST, VOID_CONFIRM = range(2)


@require("trx:void")
async def void_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Entry point: /void command — shows today's transactions for voiding."""

    return await _show_void_list(update, context)


async def _show_void_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show today's completed transactions for void selection."""
    tenant_id = get_tenant_id(update.effective_user.id)
    transactions, total = get_transaction_history(status="completed", limit=15, tenant_id=tenant_id)

    # Filter only today's transactions
    today_start = date.today()
    today_trx = [
        t for t in transactions
        if t['created_at'] and hasattr(t['created_at'], 'date')
        and t['created_at'].date() == today_start
    ]

    if not today_trx:
        text = "❌ *Void Transaksi*\n\n_Tidak ada transaksi hari ini yang bisa di-void._"
        keyboard = []
        if update.callback_query:
            await update.callback_query.edit_message_text(text, parse_mode="Markdown")
        else:
            await update.message.reply_text(text, parse_mode="Markdown")
        return ConversationHandler.END

    text = "❌ *Void Transaksi*\n\nPilih transaksi hari ini yang ingin di-void:"

    keyboard = []
    for t in today_trx:
        time_str = t['created_at'].strftime('%H:%M') if hasattr(t['created_at'], 'strftime') else ""
        label = f"{t['invoice_no']} | {time_str} | Rp{t['grand_total']:,}"
        keyboard.append([InlineKeyboardButton(label, callback_data=f"vd_sel_{t['id']}")])

    if update.callback_query:
        await update.callback_query.edit_message_text(
            text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown"
        )
    else:
        await update.message.reply_text(
            text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown"
        )

    return VOID_LIST


async def handle_void_select(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle transaction selection — show detail and confirm void."""
    query = update.callback_query
    await query.answer()
    data = query.data

    if not data.startswith("vd_sel_"):
        return VOID_LIST

    trx_id = int(data.split("_")[2])
    trx, items = get_transaction_detail(trx_id, store_team(get_tenant_id(update.effective_user.id)))

    if not trx:
        await query.edit_message_text("❌ Transaksi tidak ditemukan.")
        return ConversationHandler.END

    text = f"❌ *Void Transaksi*\n\n"
    text += f"🧾 *{trx['invoice_no']}*\n"
    text += f"📅 {trx['created_at_str']}\n"
    text += f"💳 {trx['payment_method']}\n"
    text += "━━━━━━━━━━━━━━━━━━━━\n"

    if items:
        for item in items:
            text += f"▪️ {item['product_name']} x{item['quantity']} — Rp{item['subtotal']:,}\n"
    else:
        text += "_Detail item tidak tersedia (transaksi lama)_\n"

    text += "━━━━━━━━━━━━━━━━━━━━\n"
    text += f"💰 *Total: Rp{trx['grand_total']:,}*\n\n"
    text += "⚠️ *Yakin ingin void transaksi ini?*"

    context.user_data["void_trx_id"] = trx_id

    keyboard = [
        [InlineKeyboardButton("✅ Ya, Void", callback_data=f"vd_ok_{trx_id}")],
        [InlineKeyboardButton("❌ Batal", callback_data="vd_cancel")],
    ]

    await query.edit_message_text(
        text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown"
    )
    return VOID_CONFIRM


async def handle_void_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Execute the void."""
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "vd_cancel":
        await query.edit_message_text("❌ Void dibatalkan.")
        return ConversationHandler.END

    if data.startswith("vd_ok_"):
        trx_id = int(data.split("_")[2])
        tenant_id = get_tenant_id(update.effective_user.id)
        success, message = void_transaction(trx_id, tenant_id=tenant_id)

        icon = "✅" if success else "❌"
        await query.edit_message_text(f"{icon} {message}")
        return ConversationHandler.END

    return VOID_CONFIRM


async def void_cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancel void operation."""
    await update.message.reply_text("❌ Operasi void dibatalkan.")
    return ConversationHandler.END


def get_void_conv_handler():
    """Create and return the admin void ConversationHandler."""
    return ConversationHandler(
        entry_points=[
            CommandHandler("void", void_command),
        ],
        states={
            VOID_LIST: [
                CallbackQueryHandler(handle_void_select, pattern="^vd_"),
            ],
            VOID_CONFIRM: [
                CallbackQueryHandler(handle_void_confirm, pattern="^vd_"),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", void_cancel_command),
            CommandHandler("void", void_command),
        ],
        per_user=True,
        per_chat=True,
    )
