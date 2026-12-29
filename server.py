# server.py — Nova без базы данных (всё в памяти)
# pip install fastapi uvicorn aiogram python-dotenv
import os, json, hmac, hashlib, random, string, asyncio
from datetime import datetime, timezone, timedelta
from urllib.parse import parse_qsl
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
WEBAPP_URL = os.getenv("WEBAPP_URL")
BOT_USERNAME = os.getenv("BOT_USERNAME", "nova_bot")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PORT = int(os.getenv("PORT", "3000"))

if not BOT_TOKEN: raise RuntimeError("BOT_TOKEN не задан")
if not WEBAPP_URL: raise RuntimeError("WEBAPP_URL не задан")

DAILY_BONUS = 0.001
REFERRAL_PERCENT = 0.10
TRADE_FEE = 0.02
LOTTERY_COST = 1.0
LOTTERY_WIN_CHANCE = 0.3
LOTTERY_PRIZE = 2.0

# ===== IN-MEMORY DB =====
users = {}       # user_id -> dict
txs = []         # list of dict
orders = []      # list of dict
withdrawals = [] # list of dict
tasks_done = {}  # user_id -> set(task_id)
notifications = {}  # user_id -> list of dict
order_seq = 0
tx_seq = 0
wd_seq = 0
notif_seq = 0

def gen_ref():
    return ''.join(random.choices(string.ascii_uppercase + string.digits, k=8))

def get_user(uid):
    return users.get(uid)

def ensure_user(uid, username="", referred_by=None):
    if uid not in users:
        users[uid] = {
            "user_id": uid,
            "username": username or "",
            "balance": 0.0,
            "ton_address": None,
            "ref_code": gen_ref(),
            "referred_by": referred_by,
            "last_daily": None,
            "created_at": datetime.now(timezone.utc),
        }
    return users[uid]

def add_balance(uid, amount):
    u = users.get(uid)
    if u: u["balance"] += amount

def log_tx(from_id, to_id, amount, type_):
    global tx_seq
    tx_seq += 1
    txs.append({
        "id": tx_seq, "from_id": from_id, "to_id": to_id,
        "amount": amount, "type": type_,
        "created_at": datetime.now(timezone.utc).isoformat()
    })

def notify(uid, title, body):
    global notif_seq
    notif_seq += 1
    notifications.setdefault(uid, []).append({
        "id": notif_seq, "user_id": uid, "title": title,
        "body": body, "read": False,
        "created_at": datetime.now(timezone.utc).isoformat()
    })

# ===== AUTH =====
def validate_init_data(init_data: str):
    if not init_data: return None
    try:
        params = dict(parse_qsl(init_data, keep_blank_values=True))
    except Exception:
        return None
    received_hash = params.pop("hash", None)
    if not received_hash: return None
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if calc_hash != received_hash: return None
    try:
        return json.loads(params.get("user", "{}"))
    except Exception:
        return None

def auth(request: Request):
    init_data = request.headers.get("x-init-data", "")
    user = validate_init_data(init_data)
    if not user:
        raise HTTPException(status_code=401, detail="unauthorized")
    ensure_user(user["id"], user.get("username", "") or "")
    return user

# ===== AIogram =====
def is_admin(uid): return uid == ADMIN_ID

async def cmd_start(message: types.Message):
    args = message.text.split(maxsplit=1)
    referred_by = None
    if len(args) > 1 and args[1].startswith("ref_"):
        code = args[1][4:]
        for u in users.values():
            if u["ref_code"] == code and u["user_id"] != message.from_user.id:
                referred_by = u["user_id"]; break
    ensure_user(message.from_user.id, message.from_user.username or "", referred_by=referred_by)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🚀 Открыть Nova", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])
    await message.answer(
        f"Привет, {message.from_user.first_name}!\n\n"
        "✨ Nova — твоя внутренняя валюта NV.\n100 Stars = 1 NV\n1 NV = 1 TON при выводе\n\nОткрой приложение:",
        reply_markup=kb)

async def cmd_setaddr(message: types.Message):
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /setaddr <TON адрес>"); return
    ensure_user(message.from_user.id, message.from_user.username or "")
    users[message.from_user.id]["ton_address"] = parts[1].strip()
    await message.answer(f"✅ Адрес сохранён: {parts[1].strip()}")

async def cmd_balance(message: types.Message):
    ensure_user(message.from_user.id, message.from_user.username or "")
    u = users[message.from_user.id]
    await message.answer(f"💰 Баланс: {u['balance']:.4f} NV")

async def cmd_ref(message: types.Message):
    ensure_user(message.from_user.id, message.from_user.username or "")
    u = users[message.from_user.id]
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{u['ref_code']}"
    await message.answer(f"🔗 Твоя ссылка:\n{link}\n\nЗа друга — {int(REFERRAL_PERCENT*100)}% с его покупок")

# ===== ADMIN =====
async def cmd_admin(message: types.Message):
    if not is_admin(message.from_user.id): return
    await message.answer(
        "🛠 /addnv <id> <amt> · /setnv <id> <amt> · /users · /withdrawals · /approve <id> · /stats · /broadcast <text>")

async def cmd_addnv(message: types.Message):
    if not is_admin(message.from_user.id): return
    p = message.text.split()
    if len(p) < 3: await message.answer("/addnv <id> <amt>"); return
    uid, amt = int(p[1]), float(p[2])
    ensure_user(uid, "")
    add_balance(uid, amt); log_tx(None, uid, amt, "admin_grant")
    await message.answer(f"✅ +{amt} NV → {uid}")

async def cmd_setnv(message: types.Message):
    if not is_admin(message.from_user.id): return
    p = message.text.split()
    if len(p) < 3: await message.answer("/setnv <id> <amt>"); return
    uid, amt = int(p[1]), float(p[2])
    ensure_user(uid, ""); users[uid]["balance"] = amt
    await message.answer(f"✅ Баланс {uid} = {amt} NV")

async def cmd_users(message: types.Message):
    if not is_admin(message.from_user.id): return
    if not users: await message.answer("Пользователей нет"); return
    rows = list(users.values())[-20:]
    text = "\n".join(f"`{u['user_id']}` @{u['username'] or '—'} — {u['balance']:.4f} NV" for u in rows)
    await message.answer(f"👥 Последние:\n{text}", parse_mode="Markdown")

async def cmd_withdrawals(message: types.Message):
    if not is_admin(message.from_user.id): return
    pend = [w for w in withdrawals if w["status"] == "pending"]
    if not pend: await message.answer("Заявок нет"); return
    text = "\n".join(f"#{w['id']} user={w['user_id']} {w['amount']:.4f} NV → `{w['ton_address']}`" for w in pend)
    await message.answer(f"💸 Заявки:\n{text}\n\n/approve <id>", parse_mode="Markdown")

async def cmd_approve(message: types.Message):
    if not is_admin(message.from_user.id): return
    p = message.text.split()
    if len(p) < 2: await message.answer("/approve <id>"); return
    wid = int(p[1])
    w = next((x for x in withdrawals if x["id"] == wid and x["status"] == "pending"), None)
    if not w: await message.answer("Не найдено"); return
    w["status"] = "sent"
    notify(w["user_id"], "Вывод выполнен", f"{w['amount']:.4f} NV → TON")
    await message.answer(f"✅ Заявка #{wid} подтверждена")

async def cmd_stats(message: types.Message):
    if not is_admin(message.from_user.id): return
    total = sum(u["balance"] for u in users.values())
    pend = len([w for w in withdrawals if w["status"] == "pending"])
    await message.answer(
        f"📊 Пользователей: {len(users)}\nВсего NV: {total:.4f}\nТранзакций: {len(txs)}\nЗаявок: {pend}")

async def cmd_broadcast(message: types.Message):
    if not is_admin(message.from_user.id): return
    p = message.text.split(maxsplit=1)
    if len(p) < 2: await message.answer("/broadcast <text>"); return
    sent = 0
    for u in users.values():
        try:
            await bot.send_message(u["user_id"], p[1]); sent += 1
        except Exception: pass
    await message.answer(f"✅ Отправлено: {sent}/{len(users)}")

# ===== LIFESPAN =====
bot = None; dp = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot, dp
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    for name, h in [
        ("start", cmd_start), ("setaddr", cmd_setaddr), ("balance", cmd_balance),
        ("ref", cmd_ref), ("admin", cmd_admin), ("addnv", cmd_addnv),
        ("setnv", cmd_setnv), ("users", cmd_users), ("withdrawals", cmd_withdrawals),
        ("approve", cmd_approve), ("stats", cmd_stats), ("broadcast", cmd_broadcast),
    ]:
        dp.message.register(h, Command(name))
    task = asyncio.create_task(dp.start_polling(bot))
    print("Bot started")
    yield
    task.cancel()
    await bot.session.close()

app = FastAPI(lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

@app.get("/")
async def root(): return JSONResponse({"ok": True, "name": "Nova", "currency": "NV"})

@app.get("/health")
async def health(): return {"ok": True}

@app.get("/app")
async def serve_app(): return FileResponse("index.html")
    
# ===== API =====
@app.get("/api/me")
async def api_me(request: Request):
    user = auth(request)
    u = get_user(user["id"])
    has_notif = any(not n["read"] for n in notifications.get(user["id"], []))
    return {"balance": u["balance"], "ton_address": u["ton_address"],
            "ref_code": u["ref_code"], "has_notifications": has_notif}

@app.post("/api/buy")
async def api_buy(request: Request):
    user = auth(request)
    body = await request.json()
    amount = float(body.get("amount", 0))
    if amount <= 0: raise HTTPException(400, "bad amount")
    add_balance(user["id"], amount); log_tx(None, user["id"], amount, "buy")
    u = get_user(user["id"])
    if u["referred_by"]:
        bonus = amount * REFERRAL_PERCENT
        add_balance(u["referred_by"], bonus); log_tx(None, u["referred_by"], bonus, "referral_bonus")
    notify(user["id"], "Покупка NV", f"Куплено {amount} NV")
    return {"ok": True}

@app.post("/api/withdraw")
async def api_withdraw(request: Request):
    global wd_seq
    user = auth(request)
    body = await request.json()
    amount = float(body.get("amount", 0))
    if amount <= 0: raise HTTPException(400, "bad amount")
    u = get_user(user["id"])
    if not u["ton_address"]: raise HTTPException(400, "no ton address")
    if u["balance"] < amount: raise HTTPException(400, "not enough balance")
    add_balance(user["id"], -amount); log_tx(user["id"], None, amount, "withdraw_request")
    wd_seq += 1
    withdrawals.append({"id": wd_seq, "user_id": user["id"], "amount": amount,
                        "ton_address": u["ton_address"], "status": "pending",
                        "created_at": datetime.now(timezone.utc).isoformat()})
    notify(user["id"], "Заявка на вывод", f"{amount} NV → TON")
    return {"ok": True}

@app.get("/api/history")
async def api_history(request: Request):
    user = auth(request)
    rows = [t for t in txs if t["from_id"] == user["id"] or t["to_id"] == user["id"]]
    return list(reversed(rows[-20:]))

@app.post("/api/daily")
async def api_daily(request: Request):
    user = auth(request)
    u = get_user(user["id"])
    now = datetime.now(timezone.utc)
    if u["last_daily"] and now - u["last_daily"] < timedelta(hours=24):
        raise HTTPException(400, "already claimed")
    u["last_daily"] = now
    add_balance(user["id"], DAILY_BONUS); log_tx(None, user["id"], DAILY_BONUS, "daily_bonus")
    notify(user["id"], "Ежедневный бонус", f"+{DAILY_BONUS} NV")
    return {"ok": True, "amount": DAILY_BONUS}

@app.get("/api/stats")
async def api_stats(request: Request):
    user = auth(request)
    bought = sum(t["amount"] for t in txs if t["to_id"] == user["id"] and t["type"] == "buy")
    withdrawn = sum(t["amount"] for t in txs if t["from_id"] == user["id"] and t["type"] == "withdraw_request")
    tx_count = len([t for t in txs if t["from_id"] == user["id"] or t["to_id"] == user["id"]])
    bonus = sum(t["amount"] for t in txs if t["to_id"] == user["id"] and "bonus" in t["type"])
    u = get_user(user["id"])
    return {"total_bought": bought, "total_withdrawn": withdrawn, "tx_count": tx_count,
            "total_bonus": bonus, "created_at": u["created_at"].strftime("%d.%m.%Y")}

@app.get("/api/referral")
async def api_referral(request: Request):
    user = auth(request); u = get_user(user["id"])
    return {"code": u["ref_code"], "bot": BOT_USERNAME}

# ===== TRADE =====
@app.get("/api/orders")
async def api_orders(request: Request):
    auth(request)
    return [o for o in orders if o["status"] == "open"][-30:]

@app.post("/api/order")
async def api_order(request: Request):
    global order_seq
    user = auth(request)
    body = await request.json()
    side = body.get("side"); amount = float(body.get("amount", 0)); price = float(body.get("price", 0))
    if side not in ("buy", "sell") or amount <= 0 or price <= 0: raise HTTPException(400, "bad order")
    order_seq += 1
    orders.append({"id": order_seq, "user_id": user["id"], "side": side,
                   "amount": amount, "price": price, "status": "open"})
    return {"ok": True}

@app.post("/api/take")
async def api_take(request: Request):
    user = auth(request)
    body = await request.json()
    oid = int(body.get("id", 0))
    o = next((x for x in orders if x["id"] == oid and x["status"] == "open"), None)
    if not o: raise HTTPException(404, "not found")
    if o["user_id"] == user["id"]: raise HTTPException(400, "self trade")
    seller = get_user(o["user_id"]); buyer = get_user(user["id"])
    amt = o["amount"]
    if o["side"] == "sell":
        if seller["balance"] < amt:
            o["status"] = "cancelled"; raise HTTPException(400, "seller insufficient")
        seller["balance"] -= amt; buyer["balance"] += amt * (1 - TRADE_FEE)
    else:
        if buyer["balance"] < amt: raise HTTPException(400, "buyer insufficient")
        buyer["balance"] -= amt; seller["balance"] += amt * (1 - TRADE_FEE)
    o["status"] = "filled"
    log_tx(seller["user_id"], buyer["user_id"], amt, "trade")
    return {"ok": True}

# ===== TASKS =====
TASKS = [
    {"id": "first_buy", "title": "Первая покупка NV", "reward": 0.5},
    {"id": "first_withdraw", "title": "Первый вывод", "reward": 0.5},
    {"id": "daily_once", "title": "Ежедневный бонус", "reward": 0.2},
    {"id": "set_addr", "title": "Указать TON адрес", "reward": 0.2},
    {"id": "trade_once", "title": "Совершить сделку", "reward": 0.3},
]

@app.get("/api/tasks")
async def api_tasks(request: Request):
    user = auth(request)
    done = tasks_done.get(user["id"], set())
    return [{**t, "done": t["id"] in done} for t in TASKS]

@app.post("/api/tasks/claim")
async def api_task_claim(request: Request):
    user = auth(request)
    body = await request.json()
    tid = body.get("id")
    task = next((t for t in TASKS if t["id"] == tid), None)
    if not task: raise HTTPException(404, "not found")
    done = tasks_done.setdefault(user["id"], set())
    if tid in done: raise HTTPException(400, "already done")
    done.add(tid)
    add_balance(user["id"], task["reward"]); log_tx(None, user["id"], task["reward"], "task_" + tid)
    return {"ok": True, "reward": task["reward"]}

@app.get("/api/leaderboard")
async def api_leaderboard(request: Request):
    auth(request)
    rows = sorted(users.values(), key=lambda u: u["balance"], reverse=True)[:10]
    return [{"user_id": u["user_id"], "username": u["username"] or "user", "balance": u["balance"]} for u in rows]

@app.post("/api/convert")
async def api_convert(request: Request):
    user = auth(request)
    body = await request.json()
    amount = float(body.get("amount", 0))
    if amount <= 0: raise HTTPException(400, "bad amount")
    u = get_user(user["id"])
    if u["balance"] < amount: raise HTTPException(400, "not enough balance")
    add_balance(user["id"], -amount); log_tx(user["id"], None, amount, "convert_to_ton")
    return {"ok": True}

@app.get("/api/achievements")
async def api_achievements(request: Request):
    user = auth(request); u = get_user(user["id"])
    trades = len([t for t in txs if (t["from_id"] == user["id"] or t["to_id"] == user["id"]) and t["type"] == "trade"])
    refs = len([x for x in users.values() if x["referred_by"] == user["id"]])
    return [
        {"id": "first_nv", "title": "Первые NV", "desc": "Купить 1 NV", "unlocked": u["balance"] >= 1},
        {"id": "rich", "title": "Богач", "desc": "Накопить 100 NV", "unlocked": u["balance"] >= 100},
        {"id": "trader", "title": "Трейдер", "desc": "Совершить сделку", "unlocked": trades >= 1},
        {"id": "referrer", "title": "Реферер", "desc": "Пригласить друга", "unlocked": refs >= 1},
    ]

@app.post("/api/lottery")
async def api_lottery(request: Request):
    user = auth(request); u = get_user(user["id"])
    if u["balance"] < LOTTERY_COST: raise HTTPException(400, "not enough balance")
    add_balance(user["id"], -LOTTERY_COST); log_tx(user["id"], None, LOTTERY_COST, "lottery_ticket")
    if random.random() < LOTTERY_WIN_CHANCE:
        add_balance(user["id"], LOTTERY_PRIZE); log_tx(None, user["id"], LOTTERY_PRIZE, "lottery_win")
        return {"ok": True, "win": True, "amount": LOTTERY_PRIZE}
    return {"ok": True, "win": False, "amount": 0}

@app.get("/api/notifications")
async def api_notifications(request: Request):
    user = auth(request)
    rows = notifications.get(user["id"], [])[-20:]
    for n in rows: n["read"] = True
    return rows

@app.get("/api/today")
async def api_today(request: Request):
    user = auth(request)
    today = datetime.now(timezone.utc).date()
    def is_today(ts):
        try: return datetime.fromisoformat(ts).date() == today
        except Exception: return False
    bought = sum(t["amount"] for t in txs if t["to_id"] == user["id"] and t["type"] == "buy" and is_today(t["created_at"]))
    tx_count = len([t for t in txs if (t["from_id"] == user["id"] or t["to_id"] == user["id"]) and is_today(t["created_at"])])
    bonus = sum(t["amount"] for t in txs if t["to_id"] == user["id"] and "bonus" in t["type"] and is_today(t["created_at"]))
    return {"bought": bought, "tx": tx_count, "bonus": bonus}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server:app", host="0.0.0.0", port=PORT, reload=False)
