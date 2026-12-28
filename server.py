# server.py — Nova backend
# pip install fastapi uvicorn asyncpg aiogram python-dotenv
import os, json, hmac, hashlib, random, string, asyncio
from datetime import datetime, timezone, timedelta
from urllib.parse import parse_qsl
from contextlib import asynccontextmanager

import asyncpg
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from dotenv import load_dotenv

load_dotenv()

# ===== CONFIG =====
BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
WEBAPP_URL = os.getenv("WEBAPP_URL")
BOT_USERNAME = os.getenv("BOT_USERNAME", "nova_bot")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PORT = int(os.getenv("PORT", "3000"))

if not BOT_TOKEN: raise RuntimeError("BOT_TOKEN не задан")
if not DATABASE_URL: raise RuntimeError("DATABASE_URL не задан")
if not WEBAPP_URL: raise RuntimeError("WEBAPP_URL не задан")

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

# ===== CONSTANTS =====
DAILY_BONUS = 0.001
REFERRAL_PERCENT = 0.10
TRADE_FEE = 0.02
LOTTERY_COST = 1.0
LOTTERY_WIN_CHANCE = 0.3
LOTTERY_PRIZE = 2.0

TASKS = [
    {"id": "first_buy", "title": "Первая покупка NV", "reward": 0.5, "desc": "Купи NV"},
    {"id": "first_withdraw", "title": "Первый вывод", "reward": 0.5, "desc": "Создай заявку на вывод"},
    {"id": "daily_once", "title": "Забрать ежедневный бонус", "reward": 0.2, "desc": "1 раз"},
    {"id": "set_addr", "title": "Указать TON адрес", "reward": 0.2, "desc": "/setaddr"},
    {"id": "trade_once", "title": "Совершить сделку", "reward": 0.3, "desc": "Купить/продать"},
]

ACHIEVEMENTS = [
    {"id": "first_nv", "title": "Первые NV", "desc": "Купить 1 NV", "cond": lambda u: float(u["balance"]) >= 1},
    {"id": "rich", "title": "Богач", "desc": "Накопить 100 NV", "cond": lambda u: float(u["balance"]) >= 100},
    {"id": "trader", "title": "Трейдер", "desc": "Совершить сделку", "cond": lambda u: u.get("trades", 0) >= 1},
    {"id": "referrer", "title": "Реферер", "desc": "Пригласить друга", "cond": lambda u: u.get("refs", 0) >= 1},
]

# ===== GLOBALS =====
db_pool: asyncpg.Pool | None = None
bot: Bot | None = None
dp: Dispatcher | None = None

# ===== DB =====
async def init_db():
    async with db_pool.acquire() as conn:
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id BIGINT PRIMARY KEY,
            username TEXT,
            balance NUMERIC(18,4) DEFAULT 0,
            ton_address TEXT,
            ref_code TEXT UNIQUE,
            referred_by BIGINT,
            last_daily TIMESTAMPTZ,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS tx (
            id SERIAL PRIMARY KEY,
            from_id BIGINT,
            to_id BIGINT,
            amount NUMERIC(18,4),
            type TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS withdrawals (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            amount NUMERIC(18,4),
            ton_address TEXT,
            status TEXT DEFAULT 'pending',
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS orders (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            side TEXT,
            amount NUMERIC(18,4),
            price NUMERIC(18,4),
            status TEXT DEFAULT 'open',
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS tasks_done (
            user_id BIGINT,
            task_id TEXT,
            PRIMARY KEY (user_id, task_id)
        );
        CREATE TABLE IF NOT EXISTS notifications (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            title TEXT,
            body TEXT,
            read BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        """)
    print("DB migrated")

def gen_ref_code() -> str:
    return ''.join(random.choices(string.ascii_uppercase + string.digits, k=8))

async def get_user(user_id: int):
    async with db_pool.acquire() as conn:
        return await conn.fetchrow("SELECT * FROM users WHERE user_id=$1", user_id)

async def ensure_user(user_id: int, username: str = "", referred_by: int | None = None):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM users WHERE user_id=$1", user_id)
        if row:
            return row
        code = gen_ref_code()
        await conn.execute(
            """INSERT INTO users(user_id, username, ref_code, referred_by)
               VALUES($1,$2,$3,$4) ON CONFLICT(user_id) DO NOTHING""",
            user_id, username, code, referred_by)
        return await conn.fetchrow("SELECT * FROM users WHERE user_id=$1", user_id)

async def add_balance(user_id: int, amount: float):
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE users SET balance = balance + $1 WHERE user_id=$2", amount, user_id)

async def log_tx(from_id, to_id, amount: float, type_: str):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO tx(from_id, to_id, amount, type) VALUES($1,$2,$3,$4)",
            from_id, to_id, amount, type_)

async def notify(user_id: int, title: str, body: str):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO notifications(user_id, title, body) VALUES($1,$2,$3)",
            user_id, title, body)

# ===== AUTH =====
def validate_init_data(init_data: str) -> dict | None:
    if not init_data:
        return None
    try:
        params = dict(parse_qsl(init_data, keep_blank_values=True))
    except Exception:
        return None
    received_hash = params.pop("hash", None)
    if not received_hash:
        return None
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if calc_hash != received_hash:
        return None
    try:
        return json.loads(params.get("user", "{}"))
    except Exception:
        return None

async def auth(request: Request) -> dict:
    init_data = request.headers.get("x-init-data", "")
    user = validate_init_data(init_data)
    if not user:
        raise HTTPException(status_code=401, detail="unauthorized")
    await ensure_user(user["id"], user.get("username", "") or "")
    return user

# ===== AIogram =====
def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID

async def cmd_start(message: types.Message):
    args = message.text.split(maxsplit=1)
    referred_by = None
    if len(args) > 1 and args[1].startswith("ref_"):
        code = args[1][4:]
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow("SELECT user_id FROM users WHERE ref_code=$1", code)
            if row and row["user_id"] != message.from_user.id:
                referred_by = row["user_id"]
    await ensure_user(message.from_user.id, message.from_user.username or "", referred_by=referred_by)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🚀 Открыть Nova", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])
    await message.answer(
        f"Привет, {message.from_user.first_name}!\n\n"
        "✨ Nova — твоя внутренняя валюта NV.\n"
        "100 Stars = 1 NV\n"
        "1 NV = 1 TON при выводе\n\n"
        "Открой приложение:",
        reply_markup=kb)

async def cmd_setaddr(message: types.Message):
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /setaddr <TON адрес>")
        return
    addr = parts[1].strip()
    await ensure_user(message.from_user.id, message.from_user.username or "")
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE users SET ton_address=$1 WHERE user_id=$2", addr, message.from_user.id)
    await message.answer(f"✅ Адрес сохранён: {addr}")

async def cmd_balance(message: types.Message):
    await ensure_user(message.from_user.id, message.from_user.username or "")
    u = await get_user(message.from_user.id)
    await message.answer(f"💰 Баланс: {float(u['balance']):.4f} NV")

async def cmd_ref(message: types.Message):
    await ensure_user(message.from_user.id, message.from_user.username or "")
    u = await get_user(message.from_user.id)
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{u['ref_code']}"
    await message.answer(f"🔗 Твоя реферальная ссылка:\n{link}\n\nЗа каждого друга — {int(REFERRAL_PERCENT*100)}% от его покупок NV")

# ===== ADMIN =====
async def cmd_admin(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "🛠 Команды админа:\n"
        "/addnv <user_id> <amount> — выдать NV\n"
        "/setnv <user_id> <amount> — установить баланс\n"
        "/users — последние 20 пользователей\n"
        "/withdrawals — заявки на вывод\n"
        "/approve <id> — подтвердить вывод\n"
        "/stats — общая статистика\n"
        "/broadcast <текст> — рассылка")

async def cmd_addnv(message: types.Message):
    if not is_admin(message.from_user.id): return
    parts = message.text.split()
    if len(parts) < 3:
        await message.answer("Использование: /addnv <user_id> <amount>"); return
    try:
        uid = int(parts[1]); amount = float(parts[2])
    except ValueError:
        await message.answer("Неверный формат"); return
    await ensure_user(uid, "")
    await add_balance(uid, amount)
    await log_tx(None, uid, amount, "admin_grant")
    await message.answer(f"✅ Выдано {amount} NV пользователю {uid}")

async def cmd_setnv(message: types.Message):
    if not is_admin(message.from_user.id): return
    parts = message.text.split()
    if len(parts) < 3:
        await message.answer("Использование: /setnv <user_id> <amount>"); return
    try:
        uid = int(parts[1]); amount = float(parts[2])
    except ValueError:
        await message.answer("Неверный формат"); return
    await ensure_user(uid, "")
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE users SET balance=$1 WHERE user_id=$2", amount, uid)
    await message.answer(f"✅ Баланс {uid} установлен: {amount} NV")

async def cmd_users(message: types.Message):
    if not is_admin(message.from_user.id): return
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id, username, balance FROM users ORDER BY created_at DESC LIMIT 20")
    if not rows:
        await message.answer("Пользователей нет"); return
    text = "\n".join(
        f"`{r['user_id']}` @{r['username'] or '—'} — {float(r['balance']):.4f} NV"
        for r in rows)
    await message.answer(f"👥 Последние пользователи:\n{text}", parse_mode="Markdown")

async def cmd_withdrawals(message: types.Message):
    if not is_admin(message.from_user.id): return
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM withdrawals WHERE status='pending' ORDER BY id DESC LIMIT 20")
    if not rows:
        await message.answer("Заявок нет"); return
    text = "\n".join(
        f"#{r['id']} user={r['user_id']} {float(r['amount']):.4f} NV → `{r['ton_address']}`"
        for r in rows)
    await message.answer(f"💸 Заявки на вывод:\n{text}\n\n/approve <id> — подтвердить", parse_mode="Markdown")

async def cmd_approve(message: types.Message):
    if not is_admin(message.from_user.id): return
    parts = message.text.split()
    if len(parts) < 2:
        await message.answer("Использование: /approve <id>"); return
    wid = int(parts[1])
    async with db_pool.acquire() as conn:
        w = await conn.fetchrow("SELECT * FROM withdrawals WHERE id=$1 AND status='pending'", wid)
        if not w:
            await message.answer("Заявка не найдена"); return
        await conn.execute("UPDATE withdrawals SET status='sent' WHERE id=$1", wid)
    await notify(w["user_id"], "Вывод выполнен", f"{float(w['amount']):.4f} NV → TON отправлено")
    await message.answer(f"✅ Заявка #{wid} подтверждена (отправь TON вручную на `{w['ton_address']}`)", parse_mode="Markdown")

async def cmd_stats(message: types.Message):
    if not is_admin(message.from_user.id): return
    async with db_pool.acquire() as conn:
        users = await conn.fetchval("SELECT COUNT(*) FROM users")
        total_nv = await conn.fetchval("SELECT COALESCE(SUM(balance),0) FROM users")
        tx_count = await conn.fetchval("SELECT COUNT(*) FROM tx")
        pending = await conn.fetchval("SELECT COUNT(*) FROM withdrawals WHERE status='pending'")
    await message.answer(
        f"📊 Статистика Nova:\n"
        f"Пользователей: {users}\n"
        f"Всего NV в системе: {float(total_nv):.4f}\n"
        f"Транзакций: {tx_count}\n"
        f"Заявок на вывод: {pending}")

async def cmd_broadcast(message: types.Message):
    if not is_admin(message.from_user.id): return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /broadcast <текст>"); return
    text = parts[1]
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM users")
    sent = 0
    for r in rows:
        try:
            await bot.send_message(r["user_id"], text); sent += 1
        except Exception:
            pass
    await message.answer(f"✅ Рассылка отправлена: {sent}/{len(rows)}")

# ===== LIFESPAN =====
@asynccontextmanager
async def lifespan(app: FastAPI):
    global db_pool, bot, dp
    db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    await init_db()
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    for name, handler in [
        ("start", cmd_start), ("setaddr", cmd_setaddr), ("balance", cmd_balance),
        ("ref", cmd_ref), ("admin", cmd_admin), ("addnv", cmd_addnv),
        ("setnv", cmd_setnv), ("users", cmd_users), ("withdrawals", cmd_withdrawals),
        ("approve", cmd_approve), ("stats", cmd_stats), ("broadcast", cmd_broadcast),
    ]:
        dp.message.register(handler, Command(name))
    polling_task = asyncio.create_task(dp.start_polling(bot))
    print("Bot started")
    yield
    polling_task.cancel()
    await bot.session.close()
    await db_pool.close()

# ===== FASTAPI =====
app = FastAPI(lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

@app.get("/")
async def root(): return JSONResponse({"ok": True, "name": "Nova", "currency": "NV"})

@app.get("/health")
async def health(): return {"ok": True}

@app.get("/app")
async def serve_app(): return FileResponse("app.html")

# ===== API =====
@app.get("/api/me")
async def api_me(request: Request):
    user = await auth(request)
    u = await get_user(user["id"])
    async with db_pool.acquire() as conn:
        has_notif = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM notifications WHERE user_id=$1 AND read=FALSE)", user["id"])
    return {"balance": float(u["balance"]), "ton_address": u["ton_address"],
            "ref_code": u["ref_code"], "has_notifications": has_notif}

@app.post("/api/buy")
async def api_buy(request: Request):
    user = await auth(request)
    body = await request.json()
    amount = float(body.get("amount", 0))
    if amount <= 0: raise HTTPException(400, "bad amount")
    await add_balance(user["id"], amount)
    await log_tx(None, user["id"], amount, "buy")
    u = await get_user(user["id"])
    if u["referred_by"]:
        bonus = amount * REFERRAL_PERCENT
        await add_balance(u["referred_by"], bonus)
        await log_tx(None, u["referred_by"], bonus, "referral_bonus")
    await notify(user["id"], "Покупка NV", f"Куплено {amount} NV")
    return {"ok": True}

@app.post("/api/withdraw")
async def api_withdraw(request: Request):
    user = await auth(request)
    body = await request.json()
    amount = float(body.get("amount", 0))
    if amount <= 0: raise HTTPException(400, "bad amount")
    u = await get_user(user["id"])
    if not u["ton_address"]: raise HTTPException(400, "no ton address")
    if float(u["balance"]) < amount: raise HTTPException(400, "not enough balance")
    await add_balance(user["id"], -amount)
    await log_tx(user["id"], None, amount, "withdraw_request")
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO withdrawals(user_id, amount, ton_address) VALUES($1,$2,$3)",
            user["id"], amount, u["ton_address"])
    await notify(user["id"], "Заявка на вывод", f"{amount} NV → TON")
    return {"ok": True}

@app.get("/api/history")
async def api_history(request: Request):
    user = await auth(request)
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM tx WHERE from_id=$1 OR to_id=$1 ORDER BY id DESC LIMIT 20",
            user["id"])
    return [dict(r) for r in rows]

@app.post("/api/daily")
async def api_daily(request: Request):
    user = await auth(request)
    u = await get_user(user["id"])
    async with db_pool.acquire() as conn:
        if u["last_daily"]:
            now = datetime.now(timezone.utc)
            if now - u["last_daily"] < timedelta(hours=24):
                raise HTTPException(400, "already claimed")
        await conn.execute(
            "UPDATE users SET last_daily=NOW(), balance=balance+$1 WHERE user_id=$2",
            DAILY_BONUS, user["id"])
        await log_tx(None, user["id"], DAILY_BONUS, "daily_bonus")
    await notify(user["id"], "Ежедневный бонус", f"+{DAILY_BONUS} NV")
    return {"ok": True, "amount": DAILY_BONUS}

@app.get("/api/stats")
async def api_stats(request: Request):
    user = await auth(request)
    async with db_pool.acquire() as conn:
        bought = await conn.fetchval(
            "SELECT COALESCE(SUM(amount),0) FROM tx WHERE to_id=$1 AND type='buy'", user["id"])
        withdrawn = await conn.fetchval(
            "SELECT COALESCE(SUM(amount),0) FROM tx WHERE from_id=$1 AND type='withdraw_request'", user["id"])
        tx_count = await conn.fetchval(
            "SELECT COUNT(*) FROM tx WHERE from_id=$1 OR to_id=$1", user["id"])
        bonus = await conn.fetchval(
            "SELECT COALESCE(SUM(amount),0) FROM tx WHERE to_id=$1 AND type LIKE '%bonus%'", user["id"])
        u = await conn.fetchrow("SELECT created_at FROM users WHERE user_id=$1", user["id"])
    return {"total_bought": float(bought), "total_withdrawn": float(withdrawn),
            "tx_count": tx_count, "total_bonus": float(bonus),
            "created_at": u["created_at"].strftime("%d.%m.%Y") if u["created_at"] else "—"}

@app.get("/api/referral")
async def api_referral(request: Request):
    user = await auth(request)
    u = await get_user(user["id"])
    return {"code": u["ref_code"], "bot": BOT_USERNAME}

# ===== TRADE =====
@app.get("/api/orders")
async def api_orders(request: Request):
    await auth(request)
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM orders WHERE status='open' ORDER BY id DESC LIMIT 30")
    return [dict(r) for r in rows]

@app.post("/api/order")
async def api_order(request: Request):
    user = await auth(request)
    body = await request.json()
    side = body.get("side")
    amount = float(body.get("amount", 0))
    price = float(body.get("price", 0))
    if side not in ("buy", "sell") or amount <= 0 or price <= 0:
        raise HTTPException(400, "bad order")
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO orders(user_id, side, amount, price) VALUES($1,$2,$3,$4)",
            user["id"], side, amount, price)
    return {"ok": True}

@app.post("/api/take")
async def api_take(request: Request):
    user = await auth(request)
    body = await request.json()
    oid = int(body.get("id", 0))
    async with db_pool.acquire() as conn:
        o = await conn.fetchrow("SELECT * FROM orders WHERE id=$1 AND status='open'", oid)
        if not o: raise HTTPException(404, "not found")
        if o["user_id"] == user["id"]: raise HTTPException(400, "self trade")
        seller = await conn.fetchrow("SELECT * FROM users WHERE user_id=$1", o["user_id"])
        buyer = await conn.fetchrow("SELECT * FROM users WHERE user_id=$1", user["id"])
        amt = float(o["amount"])
        if o["side"] == "sell":
            if float(seller["balance"]) < amt:
                await conn.execute("UPDATE orders SET status='cancelled' WHERE id=$1", oid)
                raise HTTPException(400, "seller insufficient")
            await conn.execute("UPDATE users SET balance=balance-$1 WHERE user_id=$2", amt, seller["user_id"])
            await conn.execute("UPDATE users SET balance=balance+$1 WHERE user_id=$2", amt*(1-TRADE_FEE), buyer["user_id"])
        else:
            if float(buyer["balance"]) < amt:
                raise HTTPException(400, "buyer insufficient")
            await conn.execute("UPDATE users SET balance=balance-$1 WHERE user_id=$2", amt, buyer["user_id"])
            await conn.execute("UPDATE users SET balance=balance+$1 WHERE user_id=$2", amt*(1-TRADE_FEE), seller["user_id"])
        await conn.execute("UPDATE orders SET status='filled' WHERE id=$1", oid)
        await log_tx(seller["user_id"], buyer["user_id"], amt, "trade")
    return {"ok": True}

# ===== TASKS =====
@app.get("/api/tasks")
async def api_tasks(request: Request):
    user = await auth(request)
    async with db_pool.acquire() as conn:
        done = await conn.fetch("SELECT task_id FROM tasks_done WHERE user_id=$1", user["id"])
        done_set = {r["task_id"] for r in done}
    return [{**t, "done": t["id"] in done_set} for t in TASKS]

@app.post("/api/tasks/claim")
async def api_task_claim(request: Request):
    user = await auth(request)
    body = await request.json()
    tid = body.get("id")
    task = next((t for t in TASKS if t["id"] == tid), None)
    if not task: raise HTTPException(404, "not found")
    async with db_pool.acquire() as conn:
        exists = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM tasks_done WHERE user_id=$1 AND task_id=$2)",
            user["id"], tid)
        if exists: raise HTTPException(400, "already done")
        await conn.execute("INSERT INTO tasks_done(user_id, task_id) VALUES($1,$2)", user["id"], tid)
    await add_balance(user["id"], task["reward"])
    await log_tx(None, user["id"], task["reward"], "task_" + tid)
    return {"ok": True, "reward": task["reward"]}

# ===== LEADERBOARD =====
@app.get("/api/leaderboard")
async def api_leaderboard(request: Request):
    await auth(request)
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id, username, balance FROM users ORDER BY balance DESC LIMIT 10")
    return [{"user_id": r["user_id"], "username": r["username"] or "user",
             "balance": float(r["balance"])} for r in rows]

# ===== CONVERT =====
@app.post("/api/convert")
async def api_convert(request: Request):
    user = await auth(request)
    body = await request.json()
    amount = float(body.get("amount", 0))
    if amount <= 0: raise HTTPException(400, "bad amount")
    u = await get_user(user["id"])
    if float(u["balance"]) < amount: raise HTTPException(400, "not enough balance")
    await add_balance(user["id"], -amount)
    await log_tx(user["id"], None, amount, "convert_to_ton")
    return {"ok": True}

# ===== ACHIEVEMENTS =====
@app.get("/api/achievements")
async def api_achievements(request: Request):
    user = await auth(request)
    u = await get_user(user["id"])
    async with db_pool.acquire() as conn:
        trades = await conn.fetchval(
            "SELECT COUNT(*) FROM tx WHERE (from_id=$1 OR to_id=$1) AND type='trade'", user["id"])
        refs = await conn.fetchval(
            "SELECT COUNT(*) FROM users WHERE referred_by=$1", user["id"])
    ctx = {"balance": float(u["balance"]), "trades": trades, "refs": refs}
    return [{**a, "unlocked": a["cond"](ctx)} for a in ACHIEVEMENTS]

# ===== LOTTERY =====
@app.post("/api/lottery")
async def api_lottery(request: Request):
    user = await auth(request)
    u = await get_user(user["id"])
    if float(u["balance"]) < LOTTERY_COST:
        raise HTTPException(400, "not enough balance")
    await add_balance(user["id"], -LOTTERY_COST)
    await log_tx(user["id"], None, LOTTERY_COST, "lottery_ticket")
    win = random.random() < LOTTERY_WIN_CHANCE
    if win:
        await add_balance(user["id"], LOTTERY_PRIZE)
        await log_tx(None, user["id"], LOTTERY_PRIZE, "lottery_win")
        return {"ok": True, "win": True, "amount": LOTTERY_PRIZE}
    return {"ok": True, "win": False, "amount": 0}

# ===== NOTIFICATIONS =====
@app.get("/api/notifications")
async def api_notifications(request: Request):
    user = await auth(request)
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM notifications WHERE user_id=$1 ORDER BY id DESC LIMIT 20", user["id"])
        await conn.execute("UPDATE notifications SET read=TRUE WHERE user_id=$1", user["id"])
    return [dict(r) for r in rows]

# ===== TODAY =====
@app.get("/api/today")
async def api_today(request: Request):
    user = await auth(request)
    async with db_pool.acquire() as conn:
        bought = await conn.fetchval(
            "SELECT COALESCE(SUM(amount),0) FROM tx WHERE to_id=$1 AND type='buy' AND created_at::date = NOW()::date",
            user["id"])
        tx_count = await conn.fetchval(
            "SELECT COUNT(*) FROM tx WHERE (from_id=$1 OR to_id=$1) AND created_at::date = NOW()::date",
            user["id"])
        bonus = await conn.fetchval(
            "SELECT COALESCE(SUM(amount),0) FROM tx WHERE to_id=$1 AND type LIKE '%bonus%' AND created_at::date = NOW()::date",
            user["id"])
    return {"bought": float(bought), "tx": tx_count, "bonus": float(bonus)}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server:app", host="0.0.0.0", port=PORT, reload=False)
