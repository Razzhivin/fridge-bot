import asyncio
import os
import logging
import uuid
import requests
from collections import defaultdict
from datetime import datetime
from contextlib import suppress
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, BotCommand, ChatMemberUpdated, LabeledPrice
from aiogram.filters import Command
from dotenv import load_dotenv

from ocr import recognize_receipt
from llm import parse_receipt_text, generate_recipes, generate_manual_recipe
from db import (
    MANUAL_RECIPE_LIMIT,
    SUBSCRIPTION_DAYS,
    SUBSCRIPTION_PRICE,
    init_db,
    add_product,
    get_fridge,
    get_expiring,
    get_all_for_cooking,
    delete_product,
    delete_expired,
    delete_all,
    get_expiration_alerts,
    mark_expiration_alert_sent,
    consume_photo_quota,
    can_process_receipt,
    activate_subscription,
    cleanup_expired_subscriptions,
    get_subscription_status,
    has_active_subscription,
    record_start,
    record_bot_activity,
    get_due_weekly_reminders,
    claim_weekly_reminder,
    mark_weekly_reminder_sent,
    reserve_manual_recipe,
    release_manual_recipe,
    is_test_drive_passed,
    mark_test_drive_passed,
)

load_dotenv()


MAX_PHOTO_BYTES = int(os.getenv("MAX_PHOTO_BYTES", str(10 * 1024 * 1024)))
MAX_COOK_PER_HOUR = int(os.getenv("MAX_COOK_PER_HOUR", "3"))
cook_usage = defaultdict(list)

# === ЛОГИРОВАНИЕ ===
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Убираем спам от aiohttp, оставляем только важное
logging.getLogger("aiogram.event").setLevel(logging.INFO)

bot = Bot(token=os.getenv("TELEGRAM_TOKEN"))
dp = Dispatcher()
pending = {}
processing = asyncio.Semaphore(2)
ALERT_CHECK_INTERVAL = 60 * 60
WEEKLY_REMINDER_CHECK_INTERVAL = 15
MANUAL_RECIPE_BUTTON = InlineKeyboardButton(text="🍳 Рецепт из моих продуктов", callback_data="manual_recipe")
RECEIPT_BUTTON = InlineKeyboardButton(text="📸 Как отправить чек", callback_data="receipt_instruction")
SUBSCRIBE_BUTTON = InlineKeyboardButton(
    text=f"⭐ Подписка за {SUBSCRIPTION_PRICE} Stars", callback_data="subscribe"
)
MANUAL_RECIPE_HINT = (
    "Напишите через запятую, что у вас есть. Например: курица, сметана, лук. "
    "Для одного продукта можно написать /recipe курица."
)


async def track_private_activity(handler, event, data):
    message = event.message if isinstance(event, CallbackQuery) else event
    user = event.from_user
    if message and message.chat.type == "private" and user and not user.is_bot:
        record_bot_activity(user.id)
    return await handler(event, data)


dp.message.outer_middleware(track_private_activity)
dp.callback_query.outer_middleware(track_private_activity)


def _consume_limit(usage, user_id, limit, period):
    now = datetime.now().timestamp()
    timestamps = [timestamp for timestamp in usage[user_id] if now - timestamp < period]
    if len(timestamps) >= limit:
        usage[user_id] = timestamps
        return False
    timestamps.append(now)
    usage[user_id] = timestamps
    return True


async def _deny_limit(message, text):
    await message.answer(text)

@dp.message(Command("start"))
async def start(msg: Message):
    user_id = msg.from_user.id
    record_start(user_id)

    if is_test_drive_passed(user_id):
        await msg.answer(
            "🧊 *С возвращением!*\n\n"
            "Твой виртуальный холодильник ждет первый настоящий чек. "
            "Просто сфотографируй его и отправь мне обычной картинкой 📸",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[MANUAL_RECIPE_BUTTON]]),
        )
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✨ Запустить тест-драйв (без чека)", callback_data="run_demo")],
        [MANUAL_RECIPE_BUTTON],
    ])

    await msg.answer(
        "Привет! Я — *FridgeBot* 🧊, твой личный помощник на кухне.\n\n"
        "Я помогаю бережливым хозяйкам вести учет продуктов, вовремя напоминаю "
        "о сроках годности и спасаю семейный бюджет от выброшенной еды. Больше "
        "не придется ломать голову над вопросом: *«Что приготовить на ужин?»*\n\n"
        "📸 *Как мы начнем?*\n"
        "Пришли мне фото бумажного чека из магазина. Я сам распознаю продукты, "
        "разложу их по полочкам и посчитаю сроки годности. Это полностью безопасно — "
        "я вижу только список покупок.\n\n"
        "🍳 *Хочешь приготовить ужин из того, что уже есть?*\n"
        "Нажми «Рецепт из моих продуктов» или сразу напиши список через запятую.",
        reply_markup=kb,
        parse_mode="Markdown"
    )

    user = msg.from_user
    if not user.is_bot:
        username = f"@{user.username}" if user.username else "нет"
        now = datetime.now().strftime("%d.%m.%Y %H:%M")
        text = (
            f"👤 *Новый пользователь — /start*\n\n"
            f"Имя: {user.full_name}\n"
            f"Username: {username}\n"
            f"ID: {user.id}\n"
            f"Дата: {now}"
        )
        await send_admin_notification(text)


# === ХЭНДЛЕРЫ ТЕСТ-ДРАЙВА ===

@dp.callback_query(F.data == "run_demo")
async def process_run_demo(cb: CallbackQuery):
    user_id = cb.from_user.id

    if is_test_drive_passed(user_id):
        await cb.answer("Вы уже проходили тест-драйв!", show_alert=True)
        await cb.message.edit_text("Виртуальный холодильник ждет ваш первый настоящий чек. Просто пришлите его фото 📸")
        return

    await cb.answer()

    # Фиксируем прохождение
    mark_test_drive_passed(user_id)

    # Отправляем алерт админу, чтобы вы видели активацию фичи!
    username = f"@{cb.from_user.username}" if cb.from_user.username else "нет"
    await send_admin_notification(
        f"✨ *Пользователь запустил Тест-драйв!*\n\n"
        f"Имя: {cb.from_user.full_name}\n"
        f"Username: {username}\n"
        f"ID: {user_id}"
    )

    await cb.message.edit_text(
        "🫙 *Заполняю тестовый холодильник...*\n\n"
        "Добавлено:\n"
        "🍗 Куриное филе — 0.7 кг (срок горит: 2 дня)\n"
        "🥛 Сметана 15% — 1 шт (срок горит: 1 день)\n"
        "🧂 Специи, соль, масло (бакалея — без срока)\n\n"
        "🤖 *Включаю ИИ-шефа для спасения продуктов...*",
        parse_mode="Markdown"
    )

    await asyncio.sleep(2.5)

    # Безопасный разделитель вместо длинного тире, ломающего Markdown
    demo_recipe = (
        "🍳 *ИИ-ШЕФ РЕКОМЕНДУЕТ: Спасаем ужин!*\n\n"
        "Так как у сметаны и курицы поджимают сроки, готовим сытное и быстрое блюдо.\n\n"
        "🥗 *Блюдо: Нежное куриное филе в чесночно-сметанном соусе*\n\n"
        "⏱ *Время приготовления:* 25 минут\n"
        "🛒 *Использовано:* Куриное филе (все 700г), Сметана (полная банка).\n\n"
        "📖 *Пошаговый рецепт:*\n"
        "1. Нарежьте куриное филе небольшими кусочками. Разогрейте сковороду с каплей растительного масла.\n"
        "2. Обжаривайте курицу на сильном огне 5-7 минут до легкой золотистой корочки, посолите по вкусу.\n"
        "3. Убавьте огонь до минимума. Добавьте в сковороду сметану. Если соус кажется густым, влейте 50 мл теплой воды.\n"
        "4. Положите любимые специи (отлично подойдет карри, черный перец или сушеный чеснок). Перемешайте.\n"
        "5. Накройте крышкой и томите на медленном огне еще 10-12 минут. Курица станет невероятно мягкой!\n\n"
        "✨ *Приятного аппетита!*\n"
        "-----------------------------------------\n"
        "🤖 Точно так же я могу разобрать ваш *настоящий чек* из магазина, автоматически рассчитать сроки годности для каждого продукта и присылать готовые идеи ужинов каждый день.\n\n"
        "👇 *Давайте проверим на вашей еде?*"
    )

    kb_upload = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📸 Инструкция как прислать чек", callback_data="receipt_instruction")]
    ])

    try:
        await cb.message.answer(demo_recipe, reply_markup=kb_upload, parse_mode="Markdown")
    except TelegramBadRequest:
        # Резервный вариант на случай непредвиденных ошибок парсинга строк
        await cb.message.answer(demo_recipe, reply_markup=kb_upload)


@dp.callback_query(F.data == "receipt_instruction")
async def process_instruction(cb: CallbackQuery):
    await cb.answer()
    await cb.message.answer(
        "👋 Всё очень просто!\n\n"
        "1. Возьмите любой бумажный чек из продуктового магазина (подойдет даже вчерашний).\n"
        "2. Сделайте четкое фото чека при хорошем освещении.\n"
        "3. **Отправьте это фото мне в чат** как обычную картинку.\n\n"
        "Я мгновенно распознаю продукты и добавлю их в ваш холодильник. "
        "Напомню, первые *4 чека — полностью бесплатны*! Жду фото 📸"
    )


@dp.message(Command("help"))
async def help_cmd(msg: Message):
    await msg.answer(
        "🧊 *FridgeBot — что я умею:*\n\n"
        "📸 *Отправь фото чека* — распознаю товары и добавлю в холодильник.\n\n"
        "*/fridge* — посмотреть, что лежит в холодильнике (сгруппировано по срочности).\n"
        "*/cook* — предложу 3 рецепта из того, что скоро испортится.\n"
        "*/recipe* — один рецепт по списку продуктов, который ты напишешь через запятую.\n"
        "*/del ID* — удалить товар по ID (можно несколько через пробел).\n"
        "*/clear_expired* — удалить всё просроченное.\n"
        "*/clear* — очистить холодильник полностью.\n"
        "*/subscribe* — активировать подписку для чеков и рецептов из списка.\n"
        "*/help* — эта справка.\n\n"
        "💎 *Тарифы:*\n"
        "• Всего 4 бесплатных чека за всё время\n"
        f"• {MANUAL_RECIPE_LIMIT} бесплатных рецепта из списка на 7 дней\n"
        f"• Подписка — {SUBSCRIPTION_PRICE} Stars на {SUBSCRIPTION_DAYS} дней без этих лимитов\n\n"
        "💡 *Как купить Stars:*\n"
        "Откройте @PremiumBot → /start → «Telegram Stars».\n\n"
        "💡 *Совет:* отправляйте чек сразу после магазина — "
        "тогда сроки годности будут точнее.",
        parse_mode="Markdown"
    )

@dp.message(F.photo)
async def handle_photo(msg: Message):
    user_id = msg.from_user.id
    cleanup_expired_subscriptions()
    if not can_process_receipt(user_id):
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⭐ Оплатить доступ", switch_inline_query_current_chat="")],
        ])
        await msg.answer(
            "🔒 Вы использовали все 4 бесплатных чека.\n\n"
            "Активируйте подписку для распознавания:\n"            
            "• Подписка — 50 Stars на 30 дней (без ограничений)\n\n"
            "Оплатить через @PremiumBot:\n"
            "1. Откройте @PremiumBot\n"
            "2. Отправьте /start\n"
            "3. Выберите «Telegram Stars»\n"
            "4. Отправьте мне фото чека — распознавание откроется\n\n"
            "Или используйте команду /subscribe.",
            reply_markup=kb,
        )
        return
    await msg.answer("🔍 Распознаю чек...")
    file = await bot.get_file(msg.photo[-1].file_id)
    file_bytes = await bot.download_file(file.file_path)
    image_bytes = file_bytes.read()
    if len(image_bytes) > MAX_PHOTO_BYTES:
        await msg.answer("📦 Фото слишком большое. Отправьте чек размером до 10 МБ.")
        return
    try:
        async with processing:
            raw_text = await asyncio.to_thread(recognize_receipt, image_bytes)
    except Exception as e:
        await msg.answer(f"❌ Ошибка OCR: {e}")
        username = f"@{msg.from_user.username}" if msg.from_user.username else "нет"
        now = datetime.now().strftime("%d.%m.%Y %H:%M")
        text = (
            f"❌ *Ошибка OCR*\n\n"
            f"Пользователь: {msg.from_user.full_name} (ID: {user_id})\n"
            f"Username: {username}\n"
            f"Ошибка: {e}\n"
            f"Дата: {now}"
        )
        await send_admin_notification(text)
        return
    try:
        async with processing:
            products, purchase_date = await asyncio.to_thread(parse_receipt_text, raw_text)
    except Exception as e:
        await msg.answer(f"❌ Ошибка парсинга: {e}")
        username = f"@{msg.from_user.username}" if msg.from_user.username else "нет"
        now = datetime.now().strftime("%d.%m.%Y %H:%M")
        text = (
            f"❌ *Ошибка парсинга чека*\n\n"
            f"Пользователь: {msg.from_user.full_name} (ID: {user_id})\n"
            f"Username: {username}\n"
            f"Ошибка: {e}\n"
            f"Дата: {now}"
        )
        await send_admin_notification(text)
        return
    if not products:
        await msg.answer("🤔 Не удалось найти товары в чеке.")
        return
    confirmation_id = uuid.uuid4().hex[:12]
    pending[confirmation_id] = {
        "user_id": msg.from_user.id,
        "products": products,
        "purchase_date": purchase_date,
    }
    lines = ["📋 *Распознанные товары:*\n"]
    for i, p in enumerate(products, 1):
        lines.append(f"{i}. {p['name']} — {p['quantity']} {p['unit']} — {p['price']} ₽")
    lines.append("\nВсё верно?")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Сохранить", callback_data=f"save:{confirmation_id}")],
        [InlineKeyboardButton(text="❌ Отменить", callback_data=f"cancel:{confirmation_id}")],
    ])
    await msg.answer("\n".join(lines), reply_markup=kb, parse_mode="Markdown")


# ==================== Telegram Stars Payment ====================

async def offer_subscription(message, user_id):
    if has_active_subscription(user_id):
        paid_until = get_subscription_status(user_id)["paid_until"]
        await message.answer(
            f"⭐ Подписка активна до {paid_until}.\n"
            "Распознавание чеков и рецепты из списка доступны без бесплатных лимитов."
        )
        return

    try:
        await bot.send_invoice(
            chat_id=user_id,
            title="Подписка FridgeBot",
            description=f"Чеки и рецепты из списка без бесплатных лимитов на {SUBSCRIPTION_DAYS} дней",
            payload="receipt_subscription",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="Подписка FridgeBot", amount=SUBSCRIPTION_PRICE)],
        )
    except TelegramAPIError:
        logging.warning("Не удалось выставить счёт пользователю %s", user_id)
        await message.answer("⚠️ Не удалось создать платёж. Попробуйте позже.")


@dp.message(Command("subscribe"))
async def cmd_subscribe(msg: Message):
    await offer_subscription(msg, msg.from_user.id)


@dp.callback_query(F.data == "subscribe", F.message.chat.type == "private")
async def subscribe_button(cb: CallbackQuery):
    await cb.answer()
    await offer_subscription(cb.message, cb.from_user.id)


@dp.pre_checkout_query()
async def handle_pre_checkout(query):
    if (query.invoice_payload == "receipt_subscription"
            and query.currency == "XTR" and query.total_amount == SUBSCRIPTION_PRICE):
        await bot.answer_pre_checkout_query(query.id, ok=True)
    else:
        await bot.answer_pre_checkout_query(query.id, ok=False, error_message="Неизвестный товар")


@dp.message(F.successful_payment)
async def handle_successful_payment(msg: Message):
    payment_id = msg.successful_payment.invoice_payload
    user_id = msg.from_user.id

    if (payment_id == "receipt_subscription" and msg.successful_payment.currency == "XTR"
            and msg.successful_payment.total_amount == SUBSCRIPTION_PRICE):
        paid_until = activate_subscription(
            user_id, amount=SUBSCRIPTION_PRICE, currency="XTR",
            payment_id=msg.successful_payment.telegram_payment_charge_id,
        )
        try:
            from datetime import datetime as dt
            until = dt.strptime(paid_until, "%Y-%m-%d").date()
            until_str = until.strftime("%d.%m.%Y")
            await msg.answer(
                f"✅ Оплата прошла успешно!\n\n"
                f"Подписка активирована до {until_str}.\n"
                "Распознавание чеков и рецепты из списка доступны без бесплатных лимитов."
            )
        except ValueError:
            until_str = paid_until
            await msg.answer("✅ Оплата прошла успешно! Подписка активирована.")

        # Уведомление админу об оплате
        username = f"@{msg.from_user.username}" if msg.from_user.username else "нет"
        now = datetime.now().strftime("%d.%m.%Y %H:%M")
        text = (
            f"💰 *Оплата получена!*\n\n"
            f"Пользователь: {msg.from_user.full_name} (ID: {user_id})\n"
            f"Username: {username}\n"
            f"Сумма: {SUBSCRIPTION_PRICE} Stars\n"
            f"Подписка до: {until_str}\n"
            f"Дата: {now}"
        )
        await send_admin_notification(text)
    else:
        logging.warning("Неизвестный платеж от пользователя %s: %s", user_id, payment_id)
        await msg.answer("⚠️ Не удалось активировать подписку. Попробуйте ещё раз.")

        # Уведомление админу о неизвестном платеже
        username = f"@{msg.from_user.username}" if msg.from_user.username else "нет"
        now = datetime.now().strftime("%d.%m.%Y %H:%M")
        text = (
            f"⚠️ *Неизвестный платёж*\n\n"
            f"Пользователь: {msg.from_user.full_name} (ID: {user_id})\n"
            f"Username: {username}\n"
            f"Payload: {payment_id}\n"
            f"Дата: {now}"
        )
        await send_admin_notification(text)

@dp.message(Command("fridge"))
async def show_fridge(msg: Message):
    from datetime import datetime
    user_id = msg.from_user.id

    def format_days_left(days_left):
        if days_left < 0:
            return f"срок годности истёк {abs(days_left)} дн. назад"
        if days_left == 0:
            return "срок годности истекает сегодня"
        if days_left == 1:
            return "срок годности: около 1 дня"
        return f"срок годности: около {days_left} дней"

    rows = get_fridge(user_id)
    if not rows:
        await msg.answer("🧊 Холодильник пуст.")
        return

    red, yellow, green, no_date = [], [], [], []
    for r in rows:
        pid, name, qty, unit, price, cat, expiry, purchase_date, status, _ = r
        if not expiry:
            no_date.append((pid, name, qty, unit))
            continue
        days_left = (datetime.strptime(expiry, "%Y-%m-%d") - datetime.now()).days
        if days_left < 0:
            red.append((pid, name, qty, unit, days_left))
        elif days_left <= 3:
            yellow.append((pid, name, qty, unit, days_left))
        else:
            green.append((pid, name, qty, unit, days_left))

    lines = ["🧊 *Холодильник:*\n"]

    if red:
        lines.append("🔴 *Просрочено / истекает сегодня:*")
        for pid, name, qty, unit, d in red[:20]:
            lines.append(f"  `[id:{pid}]` {name} — {qty} {unit} ({format_days_left(d)})")
        if len(red) > 20:
            lines.append(f"  ... и ещё {len(red) - 20}")
        lines.append("")

    if yellow:
        lines.append("🟡 *Скоро испортится (1–3 дня):*")
        for pid, name, qty, unit, d in yellow[:20]:
            lines.append(f"  `[id:{pid}]` {name} — {qty} {unit} ({format_days_left(d)})")
        if len(yellow) > 20:
            lines.append(f"  ... и ещё {len(yellow) - 20}")
        lines.append("")

    if green:
        lines.append("🟢 *Свежее:*")
        for pid, name, qty, unit, d in green[:20]:
            lines.append(f"  `[id:{pid}]` {name} — {qty} {unit} ({format_days_left(d)})")
        if len(green) > 20:
            lines.append(f"  ... и ещё {len(green) - 20}")
        lines.append("")

    if no_date:
        lines.append("⚪ *Без срока (специи, бакалея):*")
        for pid, name, qty, unit in no_date[:20]:
            lines.append(f"  `[id:{pid}]` {name} — {qty} {unit}")
        if len(no_date) > 20:
            lines.append(f"  ... и ещё {len(no_date) - 20}")

    lines.append("\n💡 Удалить: /del ID (можно несколько: /del 3 5 7)")
    text = "\n".join(lines)
    truncated = False
    if len(text) > 4000:
        text = text[:3997] + "\n\n⋯ (сообщение обрезано)"
        truncated = True
    if truncated:
        await msg.answer(text)
    else:
        try:
            await msg.answer(text, parse_mode="Markdown")
        except TelegramBadRequest:
            await msg.answer(text)

@dp.message(Command("del"))
async def delete_items(msg: Message):
    user_id = msg.from_user.id
    args = msg.text.split()[1:]
    if not args:
        await msg.answer(
            "Использование: `/del ID` или `/del ID1 ID2 ID3`\n\nID показаны в `/fridge` рядом с названием.",
            parse_mode="Markdown",
        )
        return

    deleted = 0
    not_found = []
    for arg in args:
        try:
            pid = int(arg)
            if delete_product(user_id, pid):
                deleted += 1
            else:
                not_found.append(arg)
        except ValueError:
            not_found.append(arg)

    reply = f"✅ Удалено: {deleted}"
    if not_found:
        reply += f"\n⚠️ Не найдены: {', '.join(not_found)}"
    await msg.answer(reply)

@dp.message(Command("clear_expired"))
async def clear_expired_cmd(msg: Message):
    deleted = delete_expired(msg.from_user.id)
    if deleted:
        await msg.answer(f"🗑️ Удалено просроченных товаров: {deleted}")
    else:
        await msg.answer("✨ Просроченных товаров нет.")


def _format_alert_message(rows):
    lines = ["🔔 *Сроки годности:*"]
    today = datetime.now().date()
    for product_id, user_id, name, quantity, unit, expiry in rows:
        expiry_date = datetime.strptime(expiry, "%Y-%m-%d").date()
        days_left = (expiry_date - today).days
        if days_left < 0:
            label = f"просрочено на {abs(days_left)} дн."
        elif days_left == 0:
            label = "истекает сегодня"
        elif days_left == 1:
            label = "истекает завтра"
        else:
            label = f"истекает через {days_left} дн."
        lines.append(f"• {name} — {quantity} {unit}: {label}")
    lines.append("\nОткройте /fridge для подробностей.")
    return "\n".join(lines)


async def send_expiration_alerts(user_id=None):
    rows = get_expiration_alerts(user_id=user_id)
    grouped = defaultdict(list)
    for row in rows:
        grouped[row[1]].append(row)

    for recipient_id, recipient_rows in grouped.items():
        try:
            await bot.send_message(recipient_id, _format_alert_message(recipient_rows))
        except TelegramBadRequest as error:
            if "chat not found" in str(error).lower():
                logging.info("Пользователь %s удалил бота или заблокировал его", recipient_id)
            else:
                logging.exception("Не удалось отправить уведомление пользователю %s", recipient_id)
            continue
        except Exception:
            logging.exception("Не удалось отправить уведомление пользователю %s", recipient_id)
            continue

        today = datetime.now().strftime("%Y-%m-%d")
        for product_id, _, _, _, _, expiry in recipient_rows:
            alert_type = "expired" if expiry < today else "expiring"
            mark_expiration_alert_sent(recipient_id, product_id, alert_type, today)

    return len(rows)


WEEKLY_REMINDER_THEMES = (
    (MANUAL_RECIPE_BUTTON, (
        "🍳 Что приготовить на ужин? Напишите через запятую, что у вас есть, и я предложу рецепт.",
        "🥘 Есть продукты, которые пора использовать? Пришлите список, и я подскажу простое блюдо.",
        "🍽 Не знаете, что приготовить? Расскажите, что есть на кухне, и я предложу идею для ужина.",
    )),
    (RECEIPT_BUTTON, (
        "📸 Собираетесь в магазин? Сфотографируйте чек и пришлите мне. Я помогу следить за сроками годности.",
        "🛒 Принесли продукты из магазина? Пришлите фото чека, чтобы собрать список покупок в холодильнике.",
        "🧊 Хотите вовремя использовать свежие продукты? Отправьте фото чека, и я напомню о сроках.",
    )),
)


async def send_weekly_reminders():
    for (user_id,) in get_due_weekly_reminders():
        claim = claim_weekly_reminder(user_id)
        if claim is None:
            continue
        (sent_count,) = claim
        button, texts = WEEKLY_REMINDER_THEMES[sent_count % len(WEEKLY_REMINDER_THEMES)]
        variant = sent_count // len(WEEKLY_REMINDER_THEMES) % len(texts)
        try:
            await bot.send_message(
                user_id, texts[variant],
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]),
            )
        except TelegramForbiddenError:
            logging.info("Недельное напоминание недоступно для пользователя %s", user_id)
        except Exception:
            logging.exception("Не удалось отправить недельное напоминание пользователю %s", user_id)
        else:
            mark_weekly_reminder_sent(user_id)


@dp.message(Command("clear"))
async def clear_all_cmd(msg: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑️ Да, очистить всё", callback_data=f"clear_confirm:{msg.from_user.id}")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="clear_cancel")],
    ])
    await msg.answer("⚠️ Удалить **все** товары из холодильника?", reply_markup=kb, parse_mode="Markdown")

@dp.callback_query(F.data.startswith("clear_confirm:"))
async def clear_confirm(cb: CallbackQuery):
    owner_id = int(cb.data.split(":", 1)[1])
    if owner_id != cb.from_user.id:
        await cb.answer("Это не ваш холодильник.", show_alert=True)
        return
    deleted = delete_all(cb.from_user.id)
    await cb.message.edit_text(f"🗑️ Холодильник очищен. Удалено: {deleted}")

@dp.callback_query(F.data == "clear_cancel")
async def clear_cancel(cb: CallbackQuery):
    await cb.message.edit_text("Отменено.")


# ==================== Уведомления админу ====================

@dp.my_chat_member()
async def chat_member_handler(update: ChatMemberUpdated):
    user = update.from_user
    if user and not user.is_bot:
        username = f"@{user.username}" if user.username else "нет"
        name = user.full_name
        now = datetime.now().strftime("%d.%m.%Y %H:%M")
        text = (
            f"👤 *Новый пользователь*\n\n"
            f"Имя: {name}\n"
            f"Username: {username}\n"
            f"ID: {user.id}\n"
            f"Дата: {now}"
        )
        await send_admin_notification(text)


@dp.callback_query(F.data.startswith("save:"))
async def save_products(cb: CallbackQuery):
    confirmation_id = cb.data.split(":", 1)[1]
    pending_data = pending.get(confirmation_id)
    if not pending_data:
        await cb.message.edit_text("Срок подтверждения истёк. Отправьте чек ещё раз.")
        return
    if pending_data["user_id"] != cb.from_user.id:
        await cb.answer("Это не ваш чек.", show_alert=True)
        return
    pending.pop(confirmation_id, None)

    consume_photo_quota(cb.from_user.id)

    products = pending_data["products"]
    purchase_date = pending_data.get("purchase_date")
    for p in products:
        add_product(
            cb.from_user.id,
            p["name"],
            p["quantity"],
            p["unit"],
            p["price"],
            p.get("category", "не еда"),
            purchase_date,
        )

    # Уведомление админу о чеке
    logging.info("save_products: отправка уведомления админу для пользователя %s", cb.from_user.id)
    username = f"@{cb.from_user.username}" if cb.from_user.username else "нет"
    lines = [f"🧾 *Новый чек сохранён*", "", f"Пользователь: {cb.from_user.full_name} (ID: {cb.from_user.id})"]
    if purchase_date:
        lines.append(f"Дата покупки: {purchase_date}")
    lines.append(f"Товаров: {len(products)}")
    lines.append("")
    lines.append("*Список:*")
    for i, p in enumerate(products, 1):
        if i <= 10:
            lines.append(f"{i}. {p['name']} — {p['quantity']} {p['unit']} — {p['price']} ₽")
        else:
            lines.append(f"... и ещё {len(products) - 10}")
            break
    lines.append("")
    lines.append("📱 *Холодильник обновлён.*")
    await send_admin_notification("\n".join(lines))

    await cb.message.edit_text(f"✅ Сохранено {len(products)} товаров в холодильник.")


@dp.callback_query(F.data.startswith("cancel:"))
async def cancel(cb: CallbackQuery):
    confirmation_id = cb.data.split(":", 1)[1]
    pending_data = pending.get(confirmation_id)
    if pending_data and pending_data["user_id"] != cb.from_user.id:
        await cb.answer("Это не ваш чек.", show_alert=True)
        return
    pending.pop(confirmation_id, None)
    await cb.message.edit_text("❌ Отменено.")


@dp.message(Command("cook"))
async def cook(msg: Message):
    from datetime import datetime

    user_id = msg.from_user.id
    if not _consume_limit(cook_usage, user_id, MAX_COOK_PER_HOUR, 60 * 60):
        await _deny_limit(msg, "⏳ Лимит генерации рецептов на час исчерпан. Попробуйте позже.")
        return

    products_raw = get_all_for_cooking(user_id)
    if not products_raw:
        await msg.answer(
            "🧊 В холодильнике нет продуктов для готовки.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[MANUAL_RECIPE_BUTTON]]),
        )
        return

    lines = []
    for name, qty, unit, category, expiry in products_raw:
        if expiry:
            days_left = (datetime.strptime(expiry, "%Y-%m-%d") - datetime.now()).days
            if days_left <= 3:
                marker = "🔴 СРОЧНО"
            elif days_left <= 7:
                marker = "🟡 скоро"
            else:
                marker = "🟢 свежее"
        else:
            marker = "⚪ без срока"
        lines.append(f"{marker} | {name} — {qty} {unit}")

    await send_recipe(msg, generate_recipes, "\n".join(lines))


@dp.callback_query(F.data == "manual_recipe", F.message.chat.type == "private")
async def manual_recipe_button(cb: CallbackQuery):
    await cb.answer()
    await cb.message.answer(MANUAL_RECIPE_HINT)


@dp.message(Command("recipe"), F.chat.type == "private")
async def manual_recipe_command(msg: Message, command):
    if not command.args:
        await msg.answer(MANUAL_RECIPE_HINT)
        return
    await cook_from_list(msg, command.args)


@dp.message(F.chat.type == "private", F.text.contains(","), ~F.text.startswith("/"))
async def manual_recipe_text(msg: Message):
    await cook_from_list(msg, msg.text)


async def cook_from_list(msg, raw_products):
    ingredients = [item.strip() for item in raw_products.split(",") if item.strip()]
    if (len(raw_products) > 600 or not ingredients
            or not all(any(char.isalpha() for char in item) for item in ingredients)):
        await msg.answer("Пришлите названия продуктов через запятую. Максимум 600 символов.")
        return

    allowed, reservation_id = reserve_manual_recipe(msg.from_user.id)
    if not allowed:
        await msg.answer(
            f"Вы использовали {MANUAL_RECIPE_LIMIT} бесплатных рецепта за 7 дней. "
            f"Подписка на {SUBSCRIPTION_DAYS} дней откроет рецепты из списка и распознавание чеков.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[SUBSCRIBE_BUTTON]]),
        )
        return

    delivered = False
    try:
        delivered = await send_recipe(msg, generate_manual_recipe, "\n".join(ingredients))
    finally:
        if not delivered and reservation_id is not None:
            release_manual_recipe(reservation_id)


async def send_recipe(msg, generate, product_list):
    wait_msg = await msg.answer("🍳 Думаю, что приготовить... (до 1 минуты)")
    try:
        async with processing:
            recipes = await asyncio.to_thread(generate, product_list)
        if not recipes.strip():
            raise ValueError("Сервис рецептов вернул пустой ответ")
    except requests.exceptions.Timeout:
        await wait_msg.edit_text("⏳ Сервис рецептов не ответил вовремя. Попробуйте ещё раз через минуту.")
        return False
    except requests.exceptions.RequestException:
        await wait_msg.edit_text("⚠️ Не удалось подключиться к сервису рецептов. Проверьте интернет и попробуйте позже.")
        return False
    except Exception:
        logging.exception("Ошибка генерации рецептов")
        await wait_msg.edit_text("⚠️ Не удалось приготовить ответ с рецептами. Попробуйте ещё раз.")
        return False
    try:
        await wait_msg.edit_text(recipes, parse_mode="Markdown")
    except TelegramBadRequest as error:
        if "can't parse entities" not in str(error).lower():
            raise
        await wait_msg.edit_text(recipes)
    return True

async def send_admin_notification(text: str):
    admin_id = os.getenv("ADMIN_CHAT_ID")
    if not admin_id:
        logging.warning("ADMIN_CHAT_ID не задан — уведомление не отправлено")
        return
    logging.info("Отправка уведомления админу (chat_id=%s): %s", admin_id, text[:100])
    try:
        await bot.send_message(int(admin_id), text)
        logging.info("Уведомление админу отправлено")
    except Exception:
        logging.exception("Не удалось отправить уведомление админу")


async def main():
    init_db()
    await bot.set_my_commands([
        BotCommand(command="start", description="Начать работу"),
        BotCommand(command="fridge", description="Мой холодильник"),
        BotCommand(command="cook", description="Рецепты из холодильника"),
        BotCommand(command="recipe", description="Рецепт из моего списка продуктов"),
        BotCommand(command="del", description="Удалить товар по ID"),
        BotCommand(command="clear_expired", description="Удалить просроченное"),
        BotCommand(command="clear", description="Очистить всё"),
        BotCommand(command="subscribe", description="Активировать подписку"),
        BotCommand(command="help", description="Справка"),
    ])
    async def alert_worker():
        while True:
            try:
                await send_expiration_alerts()
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("Ошибка фоновой проверки сроков")
            await asyncio.sleep(ALERT_CHECK_INTERVAL)

    async def weekly_reminder_worker():
        while True:
            try:
                await send_weekly_reminders()
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("Ошибка фоновой проверки напоминаний")
            await asyncio.sleep(WEEKLY_REMINDER_CHECK_INTERVAL)

    alert_task = asyncio.create_task(alert_worker())
    reminder_task = asyncio.create_task(weekly_reminder_worker())
    try:
        await dp.start_polling(bot)
    except asyncio.CancelledError:
        logging.info("Polling остановлен")
    finally:
        alert_task.cancel()
        reminder_task.cancel()
        with suppress(asyncio.CancelledError):
            await alert_task
        with suppress(asyncio.CancelledError):
            await reminder_task

if __name__ == "__main__":
    asyncio.run(main())
