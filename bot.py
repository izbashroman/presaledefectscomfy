"""
Бот заявок на возврат товара в предторг.
Сценарий: дата -> магазин -> дефект -> фото коробки с IMEI (IMEI распознаётся со штрихкода)
-> подтверждение -> строка в Google Sheets (+ фото в архивный чат Telegram).
"""
import asyncio
import io
import logging
import os
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import zxingcpp
from PIL import Image, ImageOps
from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup,
                      ReplyKeyboardRemove, Update)
from telegram.error import ChatMigrated
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          ConversationHandler, MessageHandler, filters)

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
log = logging.getLogger("predtorg")
logging.getLogger("httpx").setLevel(logging.WARNING)  # не писать в логи URL с токеном бота

# ---------- настройки из переменных окружения ----------
BOT_TOKEN = os.environ["BOT_TOKEN"]
SHEETS_URL = os.environ["SHEETS_URL"]          # ссылка веб-приложения Apps Script (.../exec)
SHEETS_SECRET = os.environ["SHEETS_SECRET"]    # тот же пароль, что в SECRET внутри Apps Script
ARCHIVE_CHAT_ID = (os.environ.get("ARCHIVE_CHAT_ID") or "").strip().replace(" ", "")            # чат/канал для фото (необязательно)
ALLOWED_USERS = {int(x) for x in os.environ.get("ALLOWED_USERS", "").replace(" ", "").split(",") if x}
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Europe/Kyiv"))

SHEET_STORES = "Магазины"   # необязательный лист: список магазинов в колонке A
SHEET_DEFECTS = "Дефекты"   # необязательный лист: типовые дефекты в колонке A

NEW_BTN = "➕ Новая заявка"
MAIN_KB = ReplyKeyboardMarkup([[NEW_BTN]], resize_keyboard=True)

(DATE, DATE_MANUAL, STORE, DEFECT, PHOTO, IMEI_PICK, IMEI_MANUAL, CONFIRM) = range(8)

# ---------- Google Sheets через Apps Script (без ключа Google Cloud) ----------
_cache: dict[str, tuple[float, list[str]]] = {}


def gs_call(payload: dict) -> dict:
    """POST в веб-приложение Apps Script, привязанное к таблице."""
    payload["secret"] = SHEETS_SECRET
    r = httpx.post(SHEETS_URL, json=payload, follow_redirects=True, timeout=30)
    r.raise_for_status()
    data = r.json()
    if data.get("error"):
        raise RuntimeError(f"Apps Script: {data['error']}")
    return data


def load_list(sheet_name: str) -> list[str]:
    """Список из колонки A листа (без заголовка), кэш 10 минут. Нет листа — пустой список."""
    hit = _cache.get(sheet_name)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    try:
        items = gs_call({"action": "list", "sheet": sheet_name}).get("items", [])
    except Exception:
        log.exception("list failed")
        items = []
    _cache[sheet_name] = (time.time(), items)
    return items


def append_request(d: dict) -> str:
    row = [d["created"], d["date"], d["store"], d["defect"], d["imei"],
           d.get("photo_link", ""), d["author"], str(d["user_id"]), "Новая", d["file_id"]]
    return gs_call({"action": "append", "row": row})["id"]


def lookup_imei(imei: str) -> dict:
    """Модель и грейд по IMEI из листа «Отгрузка» (через Apps Script)."""
    try:
        return gs_call({"action": "lookup", "imei": imei})
    except Exception:
        log.exception("lookup failed")
        return {}


def set_photo_link(req_id: str, link: str):
    gs_call({"action": "photo", "id": req_id, "link": link})


# ---------- IMEI ----------
def luhn_ok(num: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(num)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def imeis_from_text(text: str) -> list[str]:
    return [m for m in re.findall(r"(?<!\d)\d{15}(?!\d)", text) if luhn_ok(m)]


def decode_imeis(img_bytes: bytes) -> list[str]:
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(img_bytes))).convert("L")
    found: list[str] = []
    variants = [img, img.rotate(90, expand=True)]
    if max(img.size) < 2000:
        variants.append(img.resize((img.width * 2, img.height * 2)))
    for v in variants:
        for r in zxingcpp.read_barcodes(v):
            for imei in imeis_from_text(r.text):
                if imei not in found:
                    found.append(imei)
        if found:
            break
    return found


# ---------- хендлеры ----------
def allowed(update: Update) -> bool:
    return not ALLOWED_USERS or update.effective_user.id in ALLOWED_USERS


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.message.reply_text(f"Нет доступа. Ваш ID: {update.effective_user.id} — передайте его администратору.")
        return
    await update.message.reply_text(
        "Бот заявок на возврат в предторг.\nНажмите «➕ Новая заявка».", reply_markup=MAIN_KB)


async def new_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.message.reply_text(f"Нет доступа. Ваш ID: {update.effective_user.id}")
        return ConversationHandler.END
    context.user_data["req"] = {}
    today = datetime.now(TZ).date()
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"Сегодня {today:%d.%m}", callback_data=f"d:{today:%d.%m.%Y}"),
         InlineKeyboardButton(f"Вчера {today - timedelta(days=1):%d.%m}",
                              callback_data=f"d:{today - timedelta(days=1):%d.%m.%Y}")],
        [InlineKeyboardButton("📅 Другая дата", callback_data="d:manual")],
    ])
    await update.message.reply_text("1/4 · Дата возврата:", reply_markup=kb)
    return DATE


async def date_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    val = q.data[2:]
    if val == "manual":
        await q.edit_message_text("Введите дату в формате ДД.ММ.ГГГГ:")
        return DATE_MANUAL
    context.user_data["req"]["date"] = val
    await q.edit_message_text(f"📅 Дата: {val}")
    return await ask_store(q.message, context)


async def date_manual(update: Update, context: ContextTypes.DEFAULT_TYPE):
    txt = update.message.text.strip().replace("/", ".").replace("-", ".")
    try:
        d = datetime.strptime(txt, "%d.%m.%Y").date()
    except ValueError:
        try:
            d = datetime.strptime(txt, "%d.%m.%y").date()
        except ValueError:
            await update.message.reply_text("Не понял дату. Пример: 14.12.2026")
            return DATE_MANUAL
    if d > datetime.now(TZ).date():
        await update.message.reply_text("Дата в будущем. Введите ещё раз:")
        return DATE_MANUAL
    context.user_data["req"]["date"] = f"{d:%d.%m.%Y}"
    return await ask_store(update.message, context)


async def ask_store(message, context):
    stores = await asyncio.to_thread(load_list, SHEET_STORES)
    recent = context.user_data.get("recent_stores", [])
    options = list(dict.fromkeys(recent + stores))[:30]
    kb = (ReplyKeyboardMarkup([options[i:i + 2] for i in range(0, len(options), 2)],
                              resize_keyboard=True, one_time_keyboard=True,
                              input_field_placeholder="Магазин")
          if options else ReplyKeyboardRemove())
    await message.reply_text("2/4 · Магазин (выберите или впишите):", reply_markup=kb)
    return STORE


async def store_entered(update: Update, context: ContextTypes.DEFAULT_TYPE):
    store = update.message.text.strip()
    context.user_data["req"]["store"] = store
    recent = [s for s in context.user_data.get("recent_stores", []) if s != store]
    context.user_data["recent_stores"] = [store] + recent[:5]
    defects = await asyncio.to_thread(load_list, SHEET_DEFECTS)
    kb = (ReplyKeyboardMarkup([defects[i:i + 2] for i in range(0, min(len(defects), 20), 2)],
                              resize_keyboard=True, one_time_keyboard=True,
                              input_field_placeholder="Опишите дефект")
          if defects else ReplyKeyboardRemove())
    await update.message.reply_text("3/4 · Какой дефект? (выберите или опишите своими словами)", reply_markup=kb)
    return DEFECT


async def defect_entered(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["req"]["defect"] = update.message.text.strip()
    await update.message.reply_text(
        "4/4 · Сфотографируйте коробку так, чтобы был виден штрихкод с IMEI.",
        reply_markup=ReplyKeyboardRemove())
    return PHOTO


async def photo_received(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if msg.photo:
        file_id, kind = msg.photo[-1].file_id, "photo"
    else:
        file_id, kind = msg.document.file_id, "document"
    req = context.user_data["req"]
    req["file_id"], req["file_kind"] = file_id, kind

    await msg.reply_text("🔍 Распознаю IMEI…")
    tg_file = await context.bot.get_file(file_id)
    data = bytes(await tg_file.download_as_bytearray())
    try:
        imeis = await asyncio.to_thread(decode_imeis, data)
    except Exception:
        log.exception("decode failed")
        imeis = []

    if not imeis:
        await msg.reply_text("Штрихкод не распознан. Введите IMEI вручную (15 цифр) "
                             "или пришлите фото чётче/ближе.")
        return IMEI_MANUAL
    if len(imeis) == 1:
        req["imei"] = imeis[0]
        return await show_summary(msg, context)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(i, callback_data=f"i:{i}")] for i in imeis[:4]])
    await msg.reply_text("Найдено несколько IMEI, выберите основной (IMEI1):", reply_markup=kb)
    return IMEI_PICK


async def imei_picked(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    context.user_data["req"]["imei"] = q.data[2:]
    await q.edit_message_text(f"IMEI: {q.data[2:]}")
    return await show_summary(q.message, context)


async def imei_manual(update: Update, context: ContextTypes.DEFAULT_TYPE):
    imei = re.sub(r"\D", "", update.message.text)
    if len(imei) != 15:
        await update.message.reply_text(f"Нужно 15 цифр, а введено {len(imei)}. Попробуйте ещё раз:")
        return IMEI_MANUAL
    if not luhn_ok(imei):
        await update.message.reply_text("IMEI не проходит проверку контрольной цифры — скорее всего опечатка. "
                                        "Проверьте и введите ещё раз:")
        return IMEI_MANUAL
    context.user_data["req"]["imei"] = imei
    return await show_summary(update.message, context)


async def show_summary(message, context):
    r = context.user_data["req"]
    info = await asyncio.to_thread(lookup_imei, r["imei"])
    if info.get("model"):
        found = f"\n📦 {info['model']}" + (f" · грейд {info['grade']}" if info.get("grade") else "")
    else:
        found = "\n❓ IMEI не найден в отгрузке — проверьте номер"
    text = (f"Проверьте заявку:\n\n📅 Дата: {r['date']}\n🏬 Магазин: {r['store']}\n"
            f"⚠️ Дефект: {r['defect']}\n📱 IMEI: {r['imei']}{found}")
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Отправить", callback_data="c:ok"),
         InlineKeyboardButton("✏️ Изменить IMEI", callback_data="c:imei")],
        [InlineKeyboardButton("❌ Отмена", callback_data="c:cancel")],
    ])
    await message.reply_text(text, reply_markup=kb)
    return CONFIRM


async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    action = q.data[2:]
    if action == "cancel":
        await q.edit_message_text("Заявка отменена.")
        await q.message.reply_text("Готово.", reply_markup=MAIN_KB)
        return ConversationHandler.END
    if action == "imei":
        await q.edit_message_text("Введите IMEI вручную (15 цифр):")
        return IMEI_MANUAL

    r = context.user_data["req"]
    u = update.effective_user
    r["author"] = u.full_name + (f" (@{u.username})" if u.username else "")
    r["user_id"] = u.id
    r["created"] = datetime.now(TZ).strftime("%d.%m.%Y %H:%M")
    await q.edit_message_text("⏳ Сохраняю…")

    try:
        req_id = await asyncio.to_thread(append_request, r)
    except Exception:
        log.exception("sheets write failed")
        await q.edit_message_text("❗ Не удалось записать в таблицу. Нажмите «Отправить» ещё раз через минуту.",
                                  reply_markup=InlineKeyboardMarkup(
                                      [[InlineKeyboardButton("✅ Отправить", callback_data="c:ok")]]))
        return CONFIRM

    # фото в архивный чат + ссылка в таблицу
    global ARCHIVE_CHAT_ID
    archive_note = ""
    if not ARCHIVE_CHAT_ID:
        archive_note = "\n\n⚠️ Фото не отправлено: в Railway не задана переменная ARCHIVE_CHAT_ID."
    else:
        try:
            caption = (f"{req_id} · {r['date']} · {r['store']}\n"
                       f"IMEI {r['imei']}\n{r['defect']}\n{r['author']}")
            send = context.bot.send_photo if r["file_kind"] == "photo" else context.bot.send_document
            try:
                sent = await send(ARCHIVE_CHAT_ID, r["file_id"], caption=caption)
            except ChatMigrated as e:
                # группа стала супергруппой (часто после назначения админов) — ID сменился
                log.warning("archive chat migrated to %s — обновите ARCHIVE_CHAT_ID", e.new_chat_id)
                ARCHIVE_CHAT_ID = str(e.new_chat_id)
                archive_note = (f"\n\nℹ️ ID группы изменился на {e.new_chat_id}. "
                                f"Впишите его в ARCHIVE_CHAT_ID в Railway.")
                sent = await send(ARCHIVE_CHAT_ID, r["file_id"], caption=caption)
            chat = str(ARCHIVE_CHAT_ID)
            link = (f"https://t.me/c/{chat[4:]}/{sent.message_id}" if chat.startswith("-100")
                    else f"https://t.me/{sent.chat.username}/{sent.message_id}" if sent.chat.username else "")
            if link:
                await asyncio.to_thread(set_photo_link, req_id, link)
        except Exception as e:
            log.exception("archive failed")
            archive_note = (f"\n\n⚠️ Фото не отправлено в группу {ARCHIVE_CHAT_ID}: {e}\n"
                            f"Проверьте, что бот добавлен в группу и может писать сообщения.")

    await q.edit_message_text(f"✅ Заявка {req_id} создана\n\n📅 {r['date']} · 🏬 {r['store']}\n"
                              f"⚠️ {r['defect']}\n📱 {r['imei']}" + archive_note)
    await q.message.reply_text("Можно создать следующую.", reply_markup=MAIN_KB)
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("req", None)
    await update.message.reply_text("Отменено.", reply_markup=MAIN_KB)
    return ConversationHandler.END


async def need_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Нужно фото коробки со штрихкодом IMEI 📷 (или /cancel)")
    return PHOTO


async def chatid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Написать /chatid в группе-архиве — бот ответит её ID для ARCHIVE_CHAT_ID."""
    await update.effective_message.reply_text(f"ID этого чата: {update.effective_chat.id}")


def main():
    app = Application.builder().token(BOT_TOKEN).build()
    text = filters.TEXT & ~filters.COMMAND
    conv = ConversationHandler(
        entry_points=[CommandHandler("new", new_request), MessageHandler(filters.Regex(f"^{NEW_BTN}$"), new_request)],
        states={
            DATE: [CallbackQueryHandler(date_chosen, pattern=r"^d:")],
            DATE_MANUAL: [MessageHandler(text, date_manual)],
            STORE: [MessageHandler(text, store_entered)],
            DEFECT: [MessageHandler(text, defect_entered)],
            PHOTO: [MessageHandler(filters.PHOTO | filters.Document.IMAGE, photo_received),
                    MessageHandler(text, need_photo)],
            IMEI_PICK: [CallbackQueryHandler(imei_picked, pattern=r"^i:")],
            IMEI_MANUAL: [MessageHandler(filters.PHOTO | filters.Document.IMAGE, photo_received),
                          MessageHandler(text, imei_manual)],
            CONFIRM: [CallbackQueryHandler(confirm, pattern=r"^c:")],
        },
        fallbacks=[CommandHandler("cancel", cancel), MessageHandler(filters.Regex(f"^{NEW_BTN}$"), new_request)],
        allow_reentry=True,
    )
    app.add_handler(CommandHandler("chatid", chatid))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(conv)
    log.info("bot started")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
