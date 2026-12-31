import os
import asyncio
import json
import time
from contextlib import asynccontextmanager

from aiogram import Bot, Dispatcher, types, F
from aiogram.types import Message
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
import asyncpg
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# Настройки бота и переменные окружения
TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8274122612"))
SUPER_ADMIN_ID = int(os.getenv("SUPER_ADMIN_ID", str(ADMIN_ID)))
DATABASE_URL = os.getenv("DATABASE_URL")

WEBAPP_URL = os.getenv("WEBAPP_URL", "https://rakhmatjonablakulov-dev.github.io/tasbeh_bot/")
STROYKA_WEBAPP_URL = os.getenv("STROYKA_WEBAPP_URL", "https://samstroy.onrender.com")

if not TOKEN:
    print("⚠️ Предупреждение: BOT_TOKEN не задан!")

bot = Bot(token=TOKEN) if TOKEN else None
dp = Dispatcher()

TASKS_FILE = "tasks.json"
db_pool = None
bot_task = None


class ZikrSyncPayload(BaseModel):
    user_id: int
    username: str = ""
    total_zikr: int


class LeadRequest(BaseModel):
    owner_slug: str = "demo"
    client_name: str
    client_phone: str
    tg_user_id: int | None = None
    calc_summary: str
    total_price: float


# --- POSTGRESQL ---
async def get_db_pool():
    global db_pool
    if not DATABASE_URL:
        return None
    if db_pool is None:
        db_pool = await asyncpg.create_pool(DATABASE_URL, ssl="require", min_size=1, max_size=5)
    return db_pool


async def ensure_tables():
    pool = await get_db_pool()
    if not pool:
        return
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS tasbeh_users (
                user_id BIGINT PRIMARY KEY,
                balance BIGINT NOT NULL DEFAULT 0,
                username TEXT NOT NULL DEFAULT '',
                referred BOOLEAN NOT NULL DEFAULT FALSE,
                completed_tasks JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS leads (
                id SERIAL PRIMARY KEY,
                owner_slug VARCHAR(50),
                client_name VARCHAR(150),
                client_phone VARCHAR(50),
                tg_user_id BIGINT,
                calc_summary TEXT,
                total_price NUMERIC,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """)


async def db_get_total_users() -> int:
    pool = await get_db_pool()
    if not pool:
        return 0
    async with pool.acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM tasbeh_users")
        return int(total or 0)


async def db_get_user(user_id: int):
    pool = await get_db_pool()
    if not pool:
        return {"balance": 0, "username": "Foydalanuvchi", "completed_tasks": {}}
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT balance, username, completed_tasks FROM tasbeh_users WHERE user_id = $1", user_id)
        if row:
            tasks = row["completed_tasks"]
            if isinstance(tasks, str):
                tasks = json.loads(tasks)
            return {
                "balance": int(row["balance"] or 0),
                "username": row["username"] or "Foydalanuvchi",
                "completed_tasks": tasks or {}
            }
        await conn.execute("""
            INSERT INTO tasbeh_users (user_id, balance, username, completed_tasks)
            VALUES ($1, $2, $3, $4::jsonb)
            ON CONFLICT (user_id) DO NOTHING
        """, user_id, 0, "Admin" if user_id == ADMIN_ID else "Foydalanuvchi", json.dumps({}))
        return {
            "balance": 0,
            "username": "Admin" if user_id == ADMIN_ID else "Foydalanuvchi",
            "completed_tasks": {}
        }


async def db_update_balance_and_tasks(
    user_id: int,
    balance_change: int = 0,
    completed_tasks: dict = None,
    username: str = None,
    exact_balance: int = None
):
    pool = await get_db_pool()
    if not pool:
        return
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO tasbeh_users (user_id, balance, username, completed_tasks)
            VALUES ($1, 0, '', '{}'::jsonb)
            ON CONFLICT (user_id) DO NOTHING
        """, user_id)

        if exact_balance is not None:
            await conn.execute(
                "UPDATE tasbeh_users SET balance = GREATEST(COALESCE(balance, 0), $2) WHERE user_id = $1",
                user_id,
                int(exact_balance)
            )
        elif balance_change != 0:
            await conn.execute(
                "UPDATE tasbeh_users SET balance = GREATEST(0, COALESCE(balance, 0) + $2) WHERE user_id = $1",
                user_id,
                balance_change
            )

        if completed_tasks is not None:
            await conn.execute(
                "UPDATE tasbeh_users SET completed_tasks = $2::jsonb WHERE user_id = $1",
                user_id,
                json.dumps(completed_tasks)
            )
        if username:
            await conn.execute("UPDATE tasbeh_users SET username = $2 WHERE user_id = $1", user_id, username)


async def db_get_all_users():
    pool = await get_db_pool()
    if not pool:
        return []
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT user_id, COALESCE(balance, 0) AS balance, username
            FROM tasbeh_users
            ORDER BY COALESCE(balance, 0) DESC, user_id DESC
        """)
        return [dict(r) for r in rows]


def build_leaderboard_text(all_users: list, current_user_id: int = None) -> str:
    sorted_users = sorted(all_users, key=lambda x: int(x.get("balance") or 0), reverse=True)
    medals = ["🥇", "🥈", "🥉"]
    total_users_count = len(sorted_users)
    lines = [
        "🏆 <b>Умумий фойдаланувчилар рейтинги</b>",
        f"👥 <b>Жами иштирокчилар:</b> <b>{total_users_count} та</b>",
        "━━━━━━━━━━━━━━━━━━━\n"
    ]

    my_rank = None
    my_count = 0

    for index, u in enumerate(sorted_users, start=1):
        uid = u.get("user_id")
        name = u.get("username") or f"Фойдаланувчи {uid}"
        zikr_count = int(u.get("balance") or 0)
        if current_user_id is not None and int(uid) == int(current_user_id):
            my_rank = index
            my_count = zikr_count

        if index <= 15:
            prefix = medals[index - 1] if index <= 3 else f"<b>{index}.</b>"
            me_mark = " <i>(Сиз)</i>" if current_user_id is not None and int(uid) == int(current_user_id) else ""
            lines.append(f"{prefix} <b>{name}</b>{me_mark} — 📿 <b>{zikr_count} та</b>")

    if my_rank is not None:
        lines.append(f"\n━━━━━━━━━━━━━━━━━━━\n📌 Сизнинг ўрнингиз: <b>#{my_rank}</b> (📿 <b>{my_count} та зикр</b>)")

    return "\n".join(lines)


# --- ЗАДАЧИ ---
def load_tasks():
    if os.path.exists(TASKS_FILE):
        try:
            with open(TASKS_FILE, "r", encoding="utf-8") as f:
                tasks = json.load(f)
                current_time = time.time()
                active_tasks = [
                    task for task in tasks
                    if task.get("expires_at") is None or task.get("expires_at") > current_time
                ]
                if len(active_tasks) != len(tasks):
                    save_tasks(active_tasks)
                return active_tasks
        except Exception:
            pass
    return [{"id": 1, "title": "Фойдали каналга обуна бўлинг", "url": "https://t.me/telegram", "expires_at": None}]


def save_tasks(tasks):
    with open(TASKS_FILE, "w", encoding="utf-8") as f:
        json.dump(tasks, f, ensure_ascii=False, indent=4)


def delete_task_by_id(task_id):
    tasks = [t for t in load_tasks() if t["id"] != task_id]
    save_tasks(tasks)
    return tasks


tasks_list = load_tasks()


class AdminBroadcast(StatesGroup):
    waiting_for_message = State()


class AdminBalance(StatesGroup):
    waiting_user_id = State()
    waiting_amount = State()


class AdminTask(StatesGroup):
    waiting_title = State()
    waiting_url = State()
    waiting_hours = State()


class AdminDirectChat(StatesGroup):
    waiting_user_id = State()
    chatting = State()


class UserHelpChat(StatesGroup):
    waiting_message = State()


def is_admin(user_id: int) -> bool:
    return user_id in {ADMIN_ID, SUPER_ADMIN_ID}


def get_main_menu(user_id: int = 0):
    builder = ReplyKeyboardBuilder()
    builder.button(text="📿 Т А С Б Е Х Н И  О Ч И Ш")
    builder.button(text="🏗 СТРОЙКА")
    builder.button(text="🏆 Рейтинг")
    builder.button(text="👥 Дўстларни таклиф")
    builder.button(text="📋 Вазифалар")
    builder.button(text="🆘 ЁРДАМ")
    if is_admin(user_id):
        builder.button(text="🛠 Админ")
    builder.adjust(1, 1, 2, 2, 1)
    return builder.as_markup(resize_keyboard=True)


def get_help_cancel_menu():
    builder = ReplyKeyboardBuilder()
    builder.button(text="⬅️ Асосий меню")
    builder.adjust(1)
    return builder.as_markup(resize_keyboard=True)


def get_admin_menu():
    builder = ReplyKeyboardBuilder()
    builder.button(text="📊 Статистика")
    builder.button(text="👥 Фойдаланувчилар")
    builder.button(text="📢 Рассылка юбориш")
    builder.button(text="📿 Зикр саноғини бошқариш")
    builder.button(text="📋 Вазифа қўшиш")
    builder.button(text="📋 Вазифаларни бошқариш")
    builder.button(text="✉️ Чат / Хабар юбориш")
    builder.button(text="⬅️ Асосий меню")
    builder.adjust(2, 2, 2, 2)
    return builder.as_markup(resize_keyboard=True)


def get_chat_active_menu():
    builder = ReplyKeyboardBuilder()
    builder.button(text="🔒 Чатни ёпиш")
    builder.adjust(1)
    return builder.as_markup(resize_keyboard=True)


def get_admin_reply_keyboard(user_id: int):
    builder = InlineKeyboardBuilder()
    builder.button(text="✍️ Жавоб бериш", callback_data=f"reply_user_{user_id}")
    return builder.as_markup()


@dp.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    user_name = message.from_user.first_name or "Foydalanuvchi"

    await db_update_balance_and_tasks(user_id, balance_change=0, username=user_name)
    total_users = await db_get_total_users()

    welcome_text = (
        f"👥 <b>Жами иштирокчилар:</b> <b>{total_users} та</b>\n\n"
        f"✨ <b>Ассалому алайкум ва роҳматуллоҳи ва барокатуҳ, {user_name}!</b>\n\n"
        f"🌙 <b>«Муборак Тасбеҳ ва зикрлар»</b> ботига хуш келибсиз!\n\n"
        f"👇 <i>Қуйидаги менюдан керакли бўлимни танланг:</i>"
    )
    await message.answer(welcome_text, reply_markup=get_main_menu(user_id), parse_mode="HTML")


@dp.message(F.text == "⬅️ Асосий меню")
async def back_to_main_menu(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("✨ Асосий менюга қайтдингиз.", reply_markup=get_main_menu(message.from_user.id))


@dp.message(F.text == "🏗 СТРОЙКА")
async def open_stroyka_webapp(message: types.Message):
    builder = InlineKeyboardBuilder()
    builder.button(text="🧮 Калькулятор сметы (СТРОЙКА)", web_app=types.WebAppInfo(url=STROYKA_WEBAPP_URL))
    await message.answer(
        "🏗 <b>Калькулятор для строителей (samstroy)</b>\n\n"
        "Нажмите кнопку ниже, чтобы открыть калькулятор:",
        reply_markup=builder.as_markup(),
        parse_mode="HTML"
    )


@dp.message(F.text == "🛠 Админ")
async def open_admin_button(message: types.Message, state: FSMContext):
    await state.clear()
    await admin_panel(message)


@dp.message(F.text == "🆘 ЁРДАМ")
async def user_help_start(message: types.Message, state: FSMContext):
    await state.set_state(UserHelpChat.waiting_message)
    await message.answer(
        "🆘 <b>Ёрдам маркази</b>\n\nАдминга шу ерда савол ёки мурожаатингизни ёзинг.",
        reply_markup=get_help_cancel_menu(),
        parse_mode="HTML"
    )


@dp.message(UserHelpChat.waiting_message)
async def user_help_send_to_admin(message: types.Message, state: FSMContext):
    if message.text == "⬅️ Асосий меню":
        await state.clear()
        await message.answer("✨ Асосий менюга қайтдингиз.", reply_markup=get_main_menu(message.from_user.id))
        return
    if not bot:
        await state.clear()
        return

    u_id = message.from_user.id
    u_name = message.from_user.full_name or "Foydalanuvchi"
    header = f"🆘 <b>ЁРДАМ БЎЛИМИДАН МУРОЖААТ</b>\n👤 {u_name} | ID: <code>{u_id}</code>\n━━━━━━━━━━━━━━━\n"
    try:
        if message.text:
            await bot.send_message(ADMIN_ID, header + message.text, reply_markup=get_admin_reply_keyboard(u_id), parse_mode="HTML")
        else:
            await bot.send_message(ADMIN_ID, header, reply_markup=get_admin_reply_keyboard(u_id), parse_mode="HTML")
            await message.copy_to(ADMIN_ID)
        await state.clear()
        await message.answer("✅ Мурожаатингиз админга юборилди!", reply_markup=get_main_menu(u_id), parse_mode="HTML")
    except Exception:
        await state.clear()
        await message.answer("❌ Хабарни юборишда хатолик.", reply_markup=get_main_menu(u_id))


@dp.callback_query(F.data.startswith("reply_user_"))
async def callback_reply_to_user(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("❌ Сизда бу ҳуқуқ йўқ!", show_alert=True)
        return
    target_id = int(callback.data.split("_")[2])
    user_info = await db_get_user(target_id)
    await state.update_data(target_id=target_id, target_name=user_info.get("username") or "Foydalanuvchi")
    await state.set_state(AdminDirectChat.chatting)
    await callback.answer("Чат очилди!")
    await callback.message.answer(
        f"💬 Чат очилди: <code>{target_id}</code>",
        reply_markup=get_chat_active_menu(),
        parse_mode="HTML"
    )


@dp.message(F.text == "📿 Т А С Б Е Х Н И  О Ч И Ш")
async def open_tasbih(message: types.Message):
    builder = InlineKeyboardBuilder()
    builder.button(text="🚀 Мини-иловани ишга тушириш", web_app=types.WebAppInfo(url=WEBAPP_URL))
    await message.answer("📿 <b>Т А С Б Е Х!</b>", reply_markup=builder.as_markup(), parse_mode="HTML")


@dp.message(Command("cancel"))
async def cancel_handler(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("❌ Жараён бекор қилинди.", reply_markup=get_main_menu(message.from_user.id))


@dp.message(F.text == "🏆 Рейтинг")
async def show_leaderboard(message: types.Message):
    all_users = await db_get_all_users()
    if not all_users:
        await message.answer("📭 Ҳозирча рейтинг маълумотлари йўқ.", reply_markup=get_main_menu(message.from_user.id))
        return
    text = build_leaderboard_text(all_users, current_user_id=message.from_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=get_main_menu(message.from_user.id))


@dp.message(F.text == "👥 Дўстларни таклиф")
async def process_referral(message: types.Message):
    bot_info = await bot.get_me() if bot else None
    ref_link = f"https://t.me/{bot_info.username}?start={message.from_user.id}" if bot_info else "#"
    await message.answer(f"🔗 <b>Ҳаволангиз:</b>\n<code>{ref_link}</code>", parse_mode="HTML")


@dp.message(F.text == "📋 Вазифалар")
async def process_tasks(message: types.Message):
    global tasks_list
    tasks_list = load_tasks()
    user_data = await db_get_user(message.from_user.id)
    completed = user_data["completed_tasks"]
    active_tasks = [t for t in tasks_list if str(t["id"]) not in completed and t["id"] not in completed]
    if not active_tasks:
        await message.answer("🎉 Барча вазифалар бажарилган!", reply_markup=get_main_menu(message.from_user.id))
        return
    for task in active_tasks:
        builder = InlineKeyboardBuilder()
        builder.button(text="🔗 Бажариш", url=task["url"])
        builder.button(text="✅ Текшириш", callback_data=f"check_task_{task['id']}")
        builder.adjust(2)
        await message.answer(f"📌 <b>{task['title']}</b>", reply_markup=builder.as_markup(), parse_mode="HTML")


@dp.callback_query(F.data.startswith(("check_task_", "noop_", "ok_task_")))
async def task_callback_handler(callback: types.CallbackQuery):
    if callback.data.startswith("ok_task_"):
        try:
            await callback.message.delete()
        except Exception:
            pass
        return
    if callback.data.startswith("noop_"):
        await callback.answer("Бажарилган!", show_alert=True)
        return
    task_id = int(callback.data.split("_")[2])
    user_id = callback.from_user.id
    user_data = await db_get_user(user_id)
    completed = user_data["completed_tasks"]
    completed[str(task_id)] = True
    await db_update_balance_and_tasks(user_id, completed_tasks=completed)
    await callback.answer("Вазифа бажарилди!")
    ok_builder = InlineKeyboardBuilder()
    ok_builder.button(text="OK", callback_data=f"ok_task_{task_id}")
    await callback.message.answer("✅ Вазифа бажарилди!", reply_markup=ok_builder.as_markup())
    try:
        await callback.message.delete()
    except Exception:
        pass


@dp.message(F.web_app_data)
async def web_app_data_handler(message: Message):
    user_id = message.from_user.id
    user_name = message.from_user.first_name or "Foydalanuvchi"
    raw_data = message.web_app_data.data
    try:
        payload = json.loads(raw_data)
    except Exception:
        payload = {}

    if payload.get("action") == "open_admin" and is_admin(user_id):
        await admin_panel(message)
        return

    total_zikr = int(payload.get("total_zikr", 0) or 0)
    if total_zikr > 0:
        await db_update_balance_and_tasks(user_id=user_id, username=user_name, exact_balance=total_zikr)
        all_users = await db_get_all_users()
        rank_text = build_leaderboard_text(all_users, current_user_id=user_id)
        await message.answer(
            f"✅ Зикрлар саноғи рейтингга қўшилди: <b>{total_zikr} та зикр</b>\n\n{rank_text}",
            parse_mode="HTML",
            reply_markup=get_main_menu(user_id)
        )


@dp.message(Command("admin"))
async def admin_panel(message: types.Message):
    if not is_admin(message.from_user.id):
        await message.answer("❌ Сизда бу буйруқни ишлатиш ҳуқуқи йўқ.")
        return
    await message.answer("🛠 <b>Бошқарув панели (Админ)</b>", reply_markup=get_admin_menu(), parse_mode="HTML")


@dp.message(F.text == "📊 Статистика")
async def admin_stats(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    all_users = await db_get_all_users()
    total_zikr = sum(int(u.get("balance") or 0) for u in all_users)
    await message.answer(
        f"📊 Фойдаланувчилар: <b>{len(all_users)}</b> | Зикрлар: <b>{total_zikr}</b>",
        parse_mode="HTML",
        reply_markup=get_admin_menu()
    )


@dp.message(F.text == "👥 Фойдаланувчилар")
async def admin_users_list(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    all_users = await db_get_all_users()
    lines = [f"{i}. <b>{u['username']}</b> — <code>{u['user_id']}</code> — {u['balance']}" for i, u in enumerate(all_users[:30], 1)]
    await message.answer("\n".join(lines) or "Пусто", parse_mode="HTML", reply_markup=get_admin_menu())


@dp.message(F.text == "📢 Рассылка юбориш")
async def admin_broadcast_start(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminBroadcast.waiting_for_message)
    await message.answer("📢 Хабарни юборинг (ёки 'отмена'):")


@dp.message(AdminBroadcast.waiting_for_message)
async def admin_broadcast_send(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if message.text and message.text.lower() == "отмена":
        await state.clear()
        await message.answer("❌ Бекор қилинди.", reply_markup=get_admin_menu())
        return
    await state.clear()
    all_users = await db_get_all_users()
    sent = 0
    for u in all_users:
        try:
            if bot:
                await message.copy_to(u["user_id"])
                sent += 1
                await asyncio.sleep(0.05)
        except Exception:
            pass
    await message.answer(f"✅ Юборилди: <b>{sent}</b>", parse_mode="HTML", reply_markup=get_admin_menu())


@dp.message(F.text == "📿 Зикр саноғини бошқариш")
async def admin_balance_start(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminBalance.waiting_user_id)
    await message.answer("🆔 Telegram ID киритинг:")


@dp.message(AdminBalance.waiting_user_id)
async def admin_balance_get_id(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.update_data(target_id=int(message.text.strip()))
    await state.set_state(AdminBalance.waiting_amount)
    await message.answer("✍️ Сон киритинг (масалан 100 ёки -50):")


@dp.message(AdminBalance.waiting_amount)
async def admin_balance_get_amount(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    amount = int(message.text.strip())
    data = await state.get_data()
    await db_update_balance_and_tasks(data["target_id"], balance_change=amount)
    await state.clear()
    await message.answer("✅ Янгиланди.", reply_markup=get_admin_menu())


@dp.message(F.text == "📋 Вазифа қўшиш")
async def admin_task_start(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminTask.waiting_title)
    await message.answer("✍️ Вазифа номи:")


@dp.message(AdminTask.waiting_title)
async def admin_task_get_title(message: types.Message, state: FSMContext):
    await state.update_data(title=message.text.strip())
    await state.set_state(AdminTask.waiting_url)
    await message.answer("🔗 URL:")


@dp.message(AdminTask.waiting_url)
async def admin_task_get_url(message: types.Message, state: FSMContext):
    await state.update_data(url=message.text.strip())
    await state.set_state(AdminTask.waiting_hours)
    await message.answer("⏳ Соат (0 = чексиз):")


@dp.message(AdminTask.waiting_hours)
async def admin_task_get_hours(message: types.Message, state: FSMContext):
    hours = int(message.text.strip())
    data = await state.get_data()
    tasks = load_tasks()
    new_id = max((t["id"] for t in tasks), default=0) + 1
    tasks.append({
        "id": new_id,
        "title": data["title"],
        "url": data["url"],
        "expires_at": time.time() + hours * 3600 if hours > 0 else None
    })
    save_tasks(tasks)
    await state.clear()
    await message.answer("✅ Қўшилди.", reply_markup=get_admin_menu())


@dp.message(F.text == "📋 Вазифаларни бошқариш")
async def admin_manage_tasks(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    for t in load_tasks():
        builder = InlineKeyboardBuilder()
        builder.button(text="🗑 Ўчириш", callback_data=f"del_task_{t['id']}")
        await message.answer(f"📌 {t['title']}", reply_markup=builder.as_markup())


@dp.callback_query(F.data.startswith("del_task_"))
async def callback_delete_task(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    delete_task_by_id(int(callback.data.split("_")[2]))
    await callback.answer("Ўчирилди")


@dp.message(F.text == "✉️ Чат / Хабар юбориш")
async def admin_chat_start(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminDirectChat.waiting_user_id)
    await message.answer("🆔 ID киритинг:")


@dp.message(AdminDirectChat.waiting_user_id)
async def admin_chat_get_id(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.update_data(target_id=int(message.text.strip()))
    await state.set_state(AdminDirectChat.chatting)
    await message.answer("💬 Чат очилди.", reply_markup=get_chat_active_menu())


@dp.message(AdminDirectChat.chatting)
async def admin_chat_send_message(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if message.text in {"🔒 Чатни ёпиш", "/stop_chat"}:
        await state.clear()
        await message.answer("🔒 Чат ёпилди.", reply_markup=get_admin_menu())
        return
    data = await state.get_data()
    if bot and data.get("target_id"):
        await message.copy_to(data["target_id"])
        await message.answer("✔️ Юборилди", reply_markup=get_chat_active_menu())


@dp.message(
    F.chat.type == "private",
    ~F.from_user.id.in_({ADMIN_ID, SUPER_ADMIN_ID}),
    ~F.web_app_data,
    ~F.text.in_({
        "📿 Т А С Б Е Х Н И  О Ч И Ш",
        "🏗 СТРОЙКА",
        "🛠 Админ",
        "🏆 Рейтинг",
        "👥 Дўстларни таклиф",
        "📋 Вазифалар",
        "🆘 ЁРДАМ",
        "⬅️ Асосий меню"
    })
)
async def forward_user_message_to_admin(message: types.Message):
    if not bot:
        return
    u_id = message.from_user.id
    header = f"💬 ID: <code>{u_id}</code>\n━━━━━━━━━━━━━━━\n"
    try:
        if message.text:
            await bot.send_message(ADMIN_ID, header + message.text, reply_markup=get_admin_reply_keyboard(u_id), parse_mode="HTML")
        else:
            await bot.send_message(ADMIN_ID, header, reply_markup=get_admin_reply_keyboard(u_id), parse_mode="HTML")
            await message.copy_to(ADMIN_ID)
    except Exception:
        pass


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    global bot_task
    await get_db_pool()
    await ensure_tables()
    if bot and dp:
        await bot.delete_webhook(drop_pending_updates=True)
        bot_task = asyncio.create_task(dp.start_polling(bot))
    yield
    if bot_task:
        bot_task.cancel()
    if bot:
        await bot.session.close()
    if db_pool:
        await db_pool.close()


app = FastAPI(title="Tasbeh Bot API", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=False, allow_methods=["*"], allow_headers=["*"])


@app.get("/leaderboard")
async def api_leaderboard(limit: int = Query(default=20, ge=1, le=100)):
    await ensure_tables()
    total_users = await db_get_total_users()
    all_users = await db_get_all_users()
    return {
        "status": "ok",
        "total_users": total_users,
        "leaderboard": [
            {"rank": i, "user_id": r["user_id"], "username": r.get("username") or f"User {r['user_id']}", "total_zikr": int(r.get("balance") or 0)}
            for i, r in enumerate(all_users[:limit], 1)
        ]
    }


@app.post("/sync-zikr")
async def api_sync_zikr(payload: ZikrSyncPayload):
    if payload.user_id <= 0 or payload.total_zikr < 0:
        raise HTTPException(status_code=400, detail="Invalid payload")
    await ensure_tables()
    await db_update_balance_and_tasks(user_id=payload.user_id, username=payload.username.strip() or None, exact_balance=payload.total_zikr)
    user = await db_get_user(payload.user_id)
    return {"status": "ok", "user_id": payload.user_id, "total_zikr": int(user.get("balance") or 0)}


@app.post("/api/lead")
async def api_create_lead(lead: LeadRequest):
    await ensure_tables()
    pool = await get_db_pool()
    if pool:
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO leads (owner_slug, client_name, client_phone, tg_user_id, calc_summary, total_price) VALUES ($1,$2,$3,$4,$5,$6)",
                lead.owner_slug.lower(), lead.client_name, lead.client_phone, lead.tg_user_id, lead.calc_summary, lead.total_price
            )
    if bot:
        text = (
            f"🔥 <b>Новая заявка (СТРОЙКА)!</b>\n"
            f"👤 {lead.client_name} | 📞 {lead.client_phone}\n"
            f"📋 {lead.calc_summary}\n"
            f"💰 {lead.total_price:,.0f}"
        )
        try:
            await bot.send_message(SUPER_ADMIN_ID, text, parse_mode="HTML")
        except Exception:
            pass
    return {"status": "sent"}


@app.get("/")
async def api_root():
    return {"status": "online", "service": "bot.py"}


@app.get("/health")
async def api_health():
    return {"status": "ok"}
