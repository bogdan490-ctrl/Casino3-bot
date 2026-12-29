# server.py — Nova v4 (без БД, всё в памяти, всё в одном файле)
import os, json, hmac, hashlib, random, string, asyncio, re, io, time
from datetime import datetime, timezone, timedelta
from urllib.parse import parse_qsl
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import (InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo,
                           LabeledPrice, PreCheckoutQuery)
from dotenv import load_dotenv
from fpdf import FPDF

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
WEBAPP_URL = os.getenv("WEBAPP_URL")
BOT_USERNAME = os.getenv("BOT_USERNAME", "nova_bot")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PORT = int(os.getenv("PORT", "3000"))

if not BOT_TOKEN: raise RuntimeError("BOT_TOKEN не задан")
if not WEBAPP_URL: raise RuntimeError("WEBAPP_URL не задан")

# ===== CONFIG =====
CONFIG = {
    "buy_rate": 100.0,
    "withdraw_rate": 1.0,
    "min_withdraw": 3.0,
    "daily_bonus": 0.001,
    "ref_percent": 0.10,
    "trade_fee": 0.02,
    "p2p_fee": 0.005,
    "lottery_cost": 1.0,
    "lottery_win_chance": 0.3,
    "lottery_prize": 2.0,
    "staking_rates": {"24h": 0.0001, "7d": 0.0002, "30d": 0.0005},
    "bans": {},
    "promocodes": {},
    "flags": {
        "withdraw_enabled": True,
        "buy_enabled": True,
        "trade_enabled": True,
        "maintenance": False,
        "x2_until": None,
    },
}

# ===== STORAGE =====
users = {}
txs = []
orders = []
withdrawals = []
stakes = []
tasks_done = {}
notifications = {}
online = {}
order_seq = tx_seq = wd_seq = notif_seq = stake_seq = 0

def gen_ref(): return ''.join(random.choices(string.ascii_uppercase + string.digits, k=8))
def gen_p2p_addr(): return "NV-" + ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))
def get_user(uid): return users.get(uid)
def get_user_by_addr(addr):
    for u in users.values():
        if u.get("p2p_address") == addr: return u
    return None

def ensure_user(uid, username="", referred_by=None):
    if uid not in users:
        users[uid] = {
            "user_id": uid, "username": username or "",
            "balance": 0.0, "ton_address": None, "p2p_address": gen_p2p_addr(),
            "ref_code": gen_ref(), "referred_by": referred_by,
            "last_daily": None, "pin": None, "lang": "ru",
            "created_at": datetime.now(timezone.utc),
        }
    return users[uid]

def add_balance(uid, amount):
    u = users.get(uid)
    if u: u["balance"] += amount

def log_tx(from_id, to_id, amount, type_, meta=""):
    global tx_seq
    tx_seq += 1
    txs.append({"id": tx_seq, "from_id": from_id, "to_id": to_id,
                "amount": amount, "type": type_, "meta": meta,
                "created_at": datetime.now(timezone.utc).isoformat()})

async def notify_bot(uid, text):
    try: await bot.send_message(uid, text)
    except Exception: pass

def notify(uid, title, body):
    global notif_seq
    notif_seq += 1
    notifications.setdefault(uid, []).append({
        "id": notif_seq, "user_id": uid, "title": title, "body": body,
        "read": False, "created_at": datetime.now(timezone.utc).isoformat()})

def is_valid_ton_address(addr):
    if not addr: return False
    addr = addr.strip()
    return len(addr) == 48 and bool(re.match(r'^(EQ|UQ|kQ|0Q)[A-Za-z0-9_-]{46}$', addr))

def is_banned(uid):
    b = CONFIG["bans"].get(uid)
    if not b: return False
    if b["until"] is None: return True
    return b["until"] > time.time()

# ===== AUTH =====
def validate_init_data(init_data):
    if not init_data: return None
    try: params = dict(parse_qsl(init_data, keep_blank_values=True))
    except Exception: return None
    received_hash = params.pop("hash", None)
    if not received_hash: return None
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    if calc != received_hash: return None
    try: return json.loads(params.get("user", "{}"))
    except Exception: return None

def auth(request: Request):
    user = validate_init_data(request.headers.get("x-init-data", ""))
    if not user: raise HTTPException(401, "unauthorized")
    ensure_user(user["id"], user.get("username", "") or "")
    if is_banned(user["id"]):
        b = CONFIG["bans"][user["id"]]
        until = "навсегда" if b["until"] is None else datetime.fromtimestamp(b["until"], timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
        raise HTTPException(403, f"banned until {until}: {b.get('reason','')}")
    if CONFIG["flags"]["maintenance"] and user["id"] != ADMIN_ID:
        raise HTTPException(503, "Сервер на обслуживании")
    return user

def auth_admin(request: Request):
    user = auth(request)
    if user["id"] != ADMIN_ID: raise HTTPException(403, "not admin")
    return user

# ===== BOT =====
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
        InlineKeyboardButton(text="🚀 Открыть Nova", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await message.answer(
        f"Привет, {message.from_user.first_name}!\n\n✨ Nova — твоя внутренняя валюта NV.\n"
        f"Курс: {CONFIG['buy_rate']:.0f} Stars = 1 NV\n"
        f"Вывод: 1 NV = {CONFIG['withdraw_rate']} TON (от {CONFIG['min_withdraw']} NV)\n\n"
        "Команды: /buy <кол-во> — купить NV за Stars\n/setaddr <TON> — TON-адрес\n/balance — баланс\n/ref — реферал\n/setpin <4 цифры>",
        reply_markup=kb)

async def cmd_buy(message: types.Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        return await message.answer("Использование: /buy <количество NV>\nПример: /buy 10")
    try:
        amount = float(args[1].replace(",", "."))
    except ValueError:
        return await message.answer("Некорректное количество")
    if amount <= 0 or amount > 10000:
        return await message.answer("Количество должно быть 0–10000")
    if not CONFIG["flags"]["buy_enabled"]:
        return await message.answer("Покупка временно отключена")
    stars = int(round(amount * CONFIG["buy_rate"]))
    await message.answer_invoice(
        title="Покупка Nova (NV)",
        description=f"{amount} NV по курсу {CONFIG['buy_rate']} Stars за 1 NV",
        payload=f"buy:{amount}",
        currency="XTR",
        prices=[LabeledPrice(label="NV", amount=stars)],
    )

async def pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)

async def successful_payment(message: types.Message):
    payload = message.successful_payment.invoice_payload
    if not payload.startswith("buy:"): return
    amount = float(payload.split(":")[1])
    uid = message.from_user.id
    ensure_user(uid, message.from_user.username or "")
    add_balance(uid, amount)
    log_tx(None, uid, amount, "buy")
    u = get_user(uid)
    if u["referred_by"]:
        bonus = amount * CONFIG["ref_percent"]
        add_balance(u["referred_by"], bonus)
        log_tx(None, u["referred_by"], bonus, "referral_bonus")
    notify(uid, "Покупка NV", f"Куплено {amount} NV")
    await message.answer(f"✅ Зачислено {amount} NV")

async def cmd_setaddr(message):
    p = message.text.split(maxsplit=1)
    if len(p) < 2: return await message.answer("Использование: /setaddr <TON адрес>")
    addr = p[1].strip()
    if not is_valid_ton_address(addr): return await message.answer("❌ Неверный формат TON-адреса")
    ensure_user(message.from_user.id, message.from_user.username or "")
    users[message.from_user.id]["ton_address"] = addr
    await message.answer(f"✅ Адрес сохранён: {addr}")

async def cmd_balance(message):
    ensure_user(message.from_user.id, message.from_user.username or "")
    u = users[message.from_user.id]
    await message.answer(f"💰 Баланс: {u['balance']:.4f} NV\n📍 P2P: `{u['p2p_address']}`", parse_mode="Markdown")

async def cmd_ref(message):
    ensure_user(message.from_user.id, message.from_user.username or "")
    u = users[message.from_user.id]
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{u['ref_code']}"
    await message.answer(f"🔗 Твоя ссылка:\n{link}\n\nЗа друга — {int(CONFIG['ref_percent']*100)}%")

async def cmd_setpin(message):
    p = message.text.split()
    if len(p) < 2 or not p[1].isdigit() or len(p[1]) != 4:
        return await message.answer("/setpin <4 цифры>")
    ensure_user(message.from_user.id, message.from_user.username or "")
    users[message.from_user.id]["pin"] = p[1]
    await message.answer("✅ PIN установлен")

async def cmd_resetpin(message):
    ensure_user(message.from_user.id, message.from_user.username or "")
    users[message.from_user.id]["pin"] = None
    await message.answer("✅ PIN сброшен")

# ===== ADMIN BOT =====
async def cmd_admin(message):
    if not is_admin(message.from_user.id): return
    await message.answer(
        "🛠 /addnv <id> <amt> · /setnv <id> <amt> · /users · /withdrawals · /approve <id>\n"
        "/stats · /broadcast <text> · /setrate <buy|withdraw> <val>\n"
        "/ban <id> <hours|0> <reason> · /unban <id> · /bans\n"
        "/promo <code> <amt> <uses> · /flags · /event <hours>")

async def cmd_addnv(message):
    if not is_admin(message.from_user.id): return
    p = message.text.split()
    if len(p) < 3: return await message.answer("/addnv <id> <amt>")
    uid, amt = int(p[1]), float(p[2]); ensure_user(uid, "")
    add_balance(uid, amt); log_tx(None, uid, amt, "admin_grant")
    await message.answer(f"✅ +{amt} NV → {uid}")
    await notify_bot(uid, f"💎 Админ выдал {amt} NV")

async def cmd_setnv(message):
    if not is_admin(message.from_user.id): return
    p = message.text.split()
    if len(p) < 3: return await message.answer("/setnv <id> <amt>")
    uid, amt = int(p[1]), float(p[2]); ensure_user(uid, "")
    users[uid]["balance"] = amt
    await message.answer(f"✅ Баланс {uid} = {amt} NV")

async def cmd_users(message):
    if not is_admin(message.from_user.id): return
    if not users: return await message.answer("Пользователей нет")
    text = "\n".join(f"`{u['user_id']}` @{u['username'] or '—'} — {u['balance']:.4f} NV" for u in list(users.values())[-20:])
    await message.answer(f"👥 Последние:\n{text}", parse_mode="Markdown")

async def cmd_withdrawals(message):
    if not is_admin(message.from_user.id): return
    pend = [w for w in withdrawals if w["status"] == "pending"]
    if not pend: return await message.answer("Заявок нет")
    text = "\n".join(f"#{w['id']} user={w['user_id']} {w['amount']:.4f} NV → `{w['ton_address']}`" for w in pend)
    await message.answer(f"💸 Заявки:\n{text}\n\n/approve <id>", parse_mode="Markdown")

async def cmd_approve(message):
    if not is_admin(message.from_user.id): return
    p = message.text.split()
    if len(p) < 2: return await message.answer("/approve <id>")
    wid = int(p[1])
    w = next((x for x in withdrawals if x["id"] == wid and x["status"] == "pending"), None)
    if not w: return await message.answer("Не найдено")
    w["status"] = "sent"
    notify(w["user_id"], "Вывод выполнен", f"{w['amount']:.4f} NV → TON")
    await notify_bot(w["user_id"], f"✅ Вывод {w['amount']:.4f} NV → TON выполнен")
    await message.answer(f"✅ Заявка #{wid} подтверждена")

async def cmd_stats(message):
    if not is_admin(message.from_user.id): return
    total = sum(u["balance"] for u in users.values())
    pend = len([w for w in withdrawals if w["status"] == "pending"])
    await message.answer(
        f"📊 Юзеров: {len(users)}\nВсего NV: {total:.4f}\nТранзакций: {len(txs)}\n"
        f"Заявок: {pend}\nКурс: buy={CONFIG['buy_rate']} withdraw={CONFIG['withdraw_rate']}\n"
        f"Флаги: {CONFIG['flags']}")

async def cmd_broadcast(message):
    if not is_admin(message.from_user.id): return
    p = message.text.split(maxsplit=1)
    if len(p) < 2: return await message.answer("/broadcast <text>")
    sent = 0
    for u in users.values():
        try: await bot.send_message(u["user_id"], p[1]); sent += 1
        except Exception: pass
    await message.answer(f"✅ Отправлено: {sent}/{len(users)}")

async def cmd_setrate(message):
    if not is_admin(message.from_user.id): return
    p = message.text.split()
    if len(p) < 3: return await message.answer("/setrate <buy|withdraw> <val>")
    key, val = p[1], float(p[2])
    if key == "buy": CONFIG["buy_rate"] = val
    elif key == "withdraw": CONFIG["withdraw_rate"] = val
    else: return await message.answer("buy или withdraw")
    await message.answer(f"✅ Курс {key} = {val}")

async def cmd_ban(message):
    if not is_admin(message.from_user.id): return
    p = message.text.split(maxsplit=3)
    if len(p) < 3: return await message.answer("/ban <id> <hours|0> <reason>")
    uid = int(p[1]); hours = float(p[2]); reason = p[3] if len(p) > 3 else ""
    ensure_user(uid, "")
    CONFIG["bans"][uid] = {"until": None if hours == 0 else time.time() + hours * 3600, "reason": reason}
    await message.answer(f"🚫 Забанен {uid}")
    await notify_bot(uid, f"🚫 Ты забанен. Причина: {reason}")

async def cmd_unban(message):
    if not is_admin(message.from_user.id): return
    p = message.text.split()
    if len(p) < 2: return await message.answer("/unban <id>")
    CONFIG["bans"].pop(int(p[1]), None)
    await message.answer(f"✅ Разбанен {p[1]}")

async def cmd_bans(message):
    if not is_admin(message.from_user.id): return
    if not CONFIG["bans"]: return await message.answer("Забаненных нет")
    text = "\n".join(
        f"{uid} → {'навсегда' if b['until'] is None else datetime.fromtimestamp(b['until'], timezone.utc).strftime('%d.%m %H:%M')} — {b.get('reason','')}"
        for uid, b in CONFIG["bans"].items())
    await message.answer(f"🚫 Баны:\n{text}")

async def cmd_promo(message):
    if not is_admin(message.from_user.id): return
    p = message.text.split()
    if len(p) < 4: return await message.answer("/promo <code> <amt> <uses>")
    CONFIG["promocodes"][p[1].upper()] = {"amount": float(p[2]), "uses": 0, "max_uses": int(p[3])}
    await message.answer(f"✅ Промокод {p[1].upper()}")

async def cmd_flags(message):
    if not is_admin(message.from_user.id): return
    await message.answer(f"⚙️ Флаги:\n{json.dumps(CONFIG['flags'], indent=2, ensure_ascii=False)}")

async def cmd_event(message):
    if not is_admin(message.from_user.id): return
    p = message.text.split()
    if len(p) < 2: return await message.answer("/event <hours>")
    hours = float(p[1])
    CONFIG["flags"]["x2_until"] = time.time() + hours * 3600
    await message.answer(f"🎉 Ивент x2 на {hours} часов")

# ===== LIFESPAN =====
bot = None; dp = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot, dp
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    for name, h in [
        ("start", cmd_start), ("buy", cmd_buy), ("setaddr", cmd_setaddr),
        ("balance", cmd_balance), ("ref", cmd_ref), ("setpin", cmd_setpin),
        ("resetpin", cmd_resetpin), ("admin", cmd_admin), ("addnv", cmd_addnv),
        ("setnv", cmd_setnv), ("users", cmd_users), ("withdrawals", cmd_withdrawals),
        ("approve", cmd_approve), ("stats", cmd_stats), ("broadcast", cmd_broadcast),
        ("setrate", cmd_setrate), ("ban", cmd_ban), ("unban", cmd_unban),
        ("bans", cmd_bans), ("promo", cmd_promo), ("flags", cmd_flags), ("event", cmd_event),
    ]:
        dp.message.register(h, Command(name))
    dp.pre_checkout_query.register(pre_checkout)
    dp.message.register(successful_payment, F.successful_payment)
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

# ===== ONLINE =====
@app.post("/api/ping")
async def api_ping(request: Request):
    user = auth(request)
    online[user["id"]] = time.time()
    return {"online": sum(1 for t in online.values() if t > time.time() - 30)}

# ===== ME =====
@app.get("/api/me")
async def api_me(request: Request):
    user = auth(request)
    u = get_user(user["id"])
    online[user["id"]] = time.time()
    has_notif = any(not n["read"] for n in notifications.get(user["id"], []))
    active = sum(1 for t in online.values() if t > time.time() - 30)
    return {"balance": u["balance"], "ton_address": u["ton_address"],
            "p2p_address": u["p2p_address"], "ref_code": u["ref_code"],
            "has_notifications": has_notif, "pin_set": u["pin"] is not None,
            "lang": u["lang"], "is_admin": user["id"] == ADMIN_ID, "online": active,
            "flags": CONFIG["flags"],
            "config": {"buy_rate": CONFIG["buy_rate"], "withdraw_rate": CONFIG["withdraw_rate"],
                       "min_withdraw": CONFIG["min_withdraw"], "p2p_fee": CONFIG["p2p_fee"]}}

@app.post("/api/lang")
async def api_lang(request: Request):
    user = auth(request)
    lang = (await request.json()).get("lang", "ru")
    if lang not in ("ru", "en"): raise HTTPException(400, "bad lang")
    users[user["id"]]["lang"] = lang
    return {"ok": True}

@app.post("/api/pin/set")
async def api_pin_set(request: Request):
    user = auth(request)
    pin = str((await request.json()).get("pin", ""))
    if not pin.isdigit() or len(pin) != 4: raise HTTPException(400, "PIN 4 цифры")
    users[user["id"]]["pin"] = pin
    return {"ok": True}

@app.post("/api/pin/check")
async def api_pin_check(request: Request):
    user = auth(request)
    pin = str((await request.json()).get("pin", ""))
    return {"ok": get_user(user["id"])["pin"] == pin}

# ===== WITHDRAW =====
@app.post("/api/withdraw")
async def api_withdraw(request: Request):
    if not CONFIG["flags"]["withdraw_enabled"]: raise HTTPException(400, "Вывод отключён")
    global wd_seq
    user = auth(request)
    amount = float((await request.json()).get("amount", 0))
    if amount <= 0: raise HTTPException(400, "bad amount")
    if amount < CONFIG["min_withdraw"]: raise HTTPException(400, f"Минимум {CONFIG['min_withdraw']} NV")
    u = get_user(user["id"])
    if not u["ton_address"]: raise HTTPException(400, "Сначала /setaddr")
    if u["balance"] < amount: raise HTTPException(400, "Недостаточно NV")
    add_balance(user["id"], -amount); log_tx(user["id"], None, amount, "withdraw_request")
    wd_seq += 1
    withdrawals.append({"id": wd_seq, "user_id": user["id"], "amount": amount,
                        "ton_address": u["ton_address"], "status": "pending",
                        "created_at": datetime.now(timezone.utc).isoformat()})
    notify(user["id"], "Заявка на вывод", f"{amount} NV → TON")
    await notify_bot(user["id"], f"📤 Заявка на вывод {amount} NV создана")
    return {"ok": True, "id": wd_seq}

@app.get("/api/withdrawals/my")
async def api_my_withdrawals(request: Request):
    user = auth(request)
    return list(reversed([w for w in withdrawals if w["user_id"] == user["id"]][-20:]))

# ===== P2P =====
@app.post("/api/transfer")
async def api_transfer(request: Request):
    user = auth(request); body = await request.json()
    to_addr = str(body.get("address", "")).strip().upper()
    try: amount = float(body.get("amount", 0))
    except (TypeError, ValueError): raise HTTPException(400, "Неверное количество")
    if amount <= 0: raise HTTPException(400, "amount > 0")
    u = get_user(user["id"])
    if u["p2p_address"] == to_addr: raise HTTPException(400, "Нельзя себе")
    target = get_user_by_addr(to_addr)
    if not target: raise HTTPException(404, "Адрес не найден")
    fee = amount * CONFIG["p2p_fee"]; total = amount + fee
    if u["balance"] < total: raise HTTPException(400, f"Нужно {total:.4f} NV")
    u["balance"] -= total; target["balance"] += amount
    log_tx(user["id"], target["user_id"], amount, "p2p_transfer", f"fee={fee:.4f}")
    notify(user["id"], "Перевод", f"−{total:.4f} NV → {to_addr}")
    notify(target["user_id"], "Перевод", f"+{amount:.4f} NV")
    await notify_bot(target["user_id"], f"💰 Тебе перевели {amount:.4f} NV от @{u['username'] or u['user_id']}")
    return {"ok": True, "fee": fee, "tx_id": tx_seq}

# ===== RECEIPT =====
@app.get("/api/receipt/{tx_id}")
async def api_receipt(tx_id: int, request: Request):
    user = auth(request)
    t = next((x for x in txs if x["id"] == tx_id), None)
    if not t: raise HTTPException(404, "not found")
    if t["from_id"] != user["id"] and t["to_id"] != user["id"]: raise HTTPException(403, "not yours")
    pdf = FPDF(); pdf.add_page()
    pdf.set_font("Helvetica", "B", 20); pdf.cell(0, 12, "Nova Receipt", ln=True, align="C")
    pdf.set_font("Helvetica", "", 12); pdf.ln(6)
    pdf.cell(0, 10, f"ID: #{t['id']}", ln=True)
    pdf.cell(0, 10, f"Type: {t['type']}", ln=True)
    pdf.cell(0, 10, f"Amount: {t['amount']:.4f} NV", ln=True)
    pdf.cell(0, 10, f"From: {t['from_id'] or 'system'}", ln=True)
    pdf.cell(0, 10, f"To: {t['to_id'] or 'system'}", ln=True)
    pdf.cell(0, 10, f"Date: {t['created_at']}", ln=True)
    if t.get("meta"): pdf.cell(0, 10, f"Meta: {t['meta']}", ln=True)
    pdf.ln(6); pdf.set_font("Courier", "", 9)
    h = hashlib.sha256(f"{t['id']}{t['amount']}{t['created_at']}".encode()).hexdigest()
    pdf.multi_cell(0, 5, f"SHA256: {h}")
    buf = io.BytesIO(pdf.output(dest="S")); buf.seek(0)
    return StreamingResponse(buf, media_type="application/pdf",
                             headers={"Content-Disposition": f"attachment; filename=receipt_{t['id']}.pdf"})

# ===== HISTORY / DAILY / STATS =====
@app.get("/api/history")
async def api_history(request: Request):
    user = auth(request)
    rows = [t for t in txs if t["from_id"] == user["id"] or t["to_id"] == user["id"]]
    return list(reversed(rows[-20:]))

@app.post("/api/daily")
async def api_daily(request: Request):
    user = auth(request)
    u = get_user(user["id"]); now = datetime.now(timezone.utc)
    if u["last_daily"] and now - u["last_daily"] < timedelta(hours=24):
        raise HTTPException(400, "already claimed")
    u["last_daily"] = now
    bonus = CONFIG["daily_bonus"]
    if CONFIG["flags"]["x2_until"] and CONFIG["flags"]["x2_until"] > time.time(): bonus *= 2
    add_balance(user["id"], bonus); log_tx(None, user["id"], bonus, "daily_bonus")
    notify(user["id"], "Ежедневный бонус", f"+{bonus} NV")
    return {"ok": True, "amount": bonus}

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
    user = auth(request)
    rows = []
    for o in orders:
        if o["status"] != "open": continue
        u = get_user(o["user_id"])
        rows.append({"id": o["id"], "user_id": o["user_id"], "username": u["username"] if u else "",
                     "side": o["side"], "amount": o["amount"], "price": o["price"],
                     "mine": o["user_id"] == user["id"]})
    return list(reversed(rows[-30:]))

@app.post("/api/order")
async def api_order(request: Request):
    if not CONFIG["flags"]["trade_enabled"]: raise HTTPException(400, "Торговля отключена")
    global order_seq
    user = auth(request); body = await request.json()
    side = body.get("side")
    try: amount = float(body.get("amount", 0)); price = float(body.get("price", 0))
    except (TypeError, ValueError): raise HTTPException(400, "Неверные числа")
    if side not in ("buy", "sell"): raise HTTPException(400, "side buy/sell")
    if amount <= 0 or price <= 0: raise HTTPException(400, "amount и price > 0")
    u = get_user(user["id"])
    if side == "sell" and u["balance"] < amount: raise HTTPException(400, "Недостаточно NV")
    order_seq += 1
    orders.append({"id": order_seq, "user_id": user["id"], "side": side, "amount": amount,
                   "price": price, "status": "open", "created_at": datetime.now(timezone.utc).isoformat()})
    return {"ok": True, "id": order_seq}

@app.post("/api/take")
async def api_take(request: Request):
    if not CONFIG["flags"]["trade_enabled"]: raise HTTPException(400, "Торговля отключена")
    user = auth(request); body = await request.json()
    try: oid = int(body.get("id", 0))
    except (TypeError, ValueError): raise HTTPException(400, "Неверный id")
    o = next((x for x in orders if x["id"] == oid), None)
    if not o: raise HTTPException(404, "Заявка не найдена")
    if o["status"] != "open": raise HTTPException(400, f"Заявка уже {o['status']}")
    if o["user_id"] == user["id"]: raise HTTPException(400, "Нельзя свою")
    seller = get_user(o["user_id"]); buyer = get_user(user["id"]); amt = float(o["amount"])
    if o["side"] == "sell":
        if seller["balance"] < amt: o["status"] = "cancelled"; raise HTTPException(400, "У продавца мало NV")
        seller["balance"] -= amt; buyer["balance"] += amt * (1 - CONFIG["trade_fee"])
        log_tx(seller["user_id"], buyer["user_id"], amt, "trade")
    else:
        if buyer["balance"] < amt: raise HTTPException(400, "У тебя мало NV")
        buyer["balance"] -= amt; seller["balance"] += amt * (1 - CONFIG["trade_fee"])
        log_tx(buyer["user_id"], seller["user_id"], amt, "trade")
    o["status"] = "filled"
    notify(seller["user_id"], "Сделка", f"{amt} NV"); notify(buyer["user_id"], "Сделка", f"{amt} NV")
    await notify_bot(seller["user_id"], f"🤝 Сделка: {amt} NV")
    await notify_bot(buyer["user_id"], f"🤝 Сделка: {amt} NV")
    return {"ok": True}

@app.post("/api/order/cancel")
async def api_order_cancel(request: Request):
    user = auth(request); body = await request.json()
    try: oid = int(body.get("id", 0))
    except (TypeError, ValueError): raise HTTPException(400, "Неверный id")
    o = next((x for x in orders if x["id"] == oid), None)
    if not o: raise HTTPException(404, "not found")
    if o["user_id"] != user["id"]: raise HTTPException(400, "Не твоя")
    if o["status"] != "open": raise HTTPException(400, "Уже не активна")
    o["status"] = "cancelled"
    return {"ok": True}

# ===== TASKS =====
TASKS = [{"id": "first_buy", "title": "Первая покупка NV", "reward": 0.5},
         {"id": "first_withdraw", "title": "Первый вывод", "reward": 0.5},
         {"id": "daily_once", "title": "Ежедневный бонус", "reward": 0.2},
         {"id": "set_addr", "title": "Указать TON адрес", "reward": 0.2},
         {"id": "trade_once", "title": "Совершить сделку", "reward": 0.3}]

@app.get("/api/tasks")
async def api_tasks(request: Request):
    user = auth(request); done = tasks_done.get(user["id"], set())
    return [{**t, "done": t["id"] in done} for t in TASKS]

@app.post("/api/tasks/claim")
async def api_task_claim(request: Request):
    user = auth(request); tid = (await request.json()).get("id")
    task = next((t for t in TASKS if t["id"] == tid), None)
    if not task: raise HTTPException(404, "not found")
    done = tasks_done.setdefault(user["id"], set())
    if tid in done: raise HTTPException(400, "Уже выполнено")
    done.add(tid); add_balance(user["id"], task["reward"]); log_tx(None, user["id"], task["reward"], "task_" + tid)
    return {"ok": True, "reward": task["reward"]}

@app.get("/api/leaderboard")
async def api_leaderboard(request: Request):
    auth(request)
    rows = sorted(users.values(), key=lambda u: u["balance"], reverse=True)[:10]
    return [{"user_id": u["user_id"], "username": u["username"] or "user", "balance": u["balance"]} for u in rows]

@app.post("/api/convert")
async def api_convert(request: Request):
    user = auth(request); amount = float((await request.json()).get("amount", 0))
    if amount <= 0: raise HTTPException(400, "amount > 0")
    u = get_user(user["id"])
    if u["balance"] < amount: raise HTTPException(400, "Недостаточно NV")
    add_balance(user["id"], -amount); log_tx(user["id"], None, amount, "convert_to_ton")
    return {"ok": True}

@app.get("/api/achievements")
async def api_achievements(request: Request):
    user = auth(request); u = get_user(user["id"])
    trades = len([t for t in txs if (t["from_id"] == user["id"] or t["to_id"] == user["id"]) and t["type"] == "trade"])
    refs = len([x for x in users.values() if x["referred_by"] == user["id"]])
    return [{"id": "first_nv", "title": "Первые NV", "desc": "Купить 1 NV", "unlocked": u["balance"] >= 1},
            {"id": "rich", "title": "Богач", "desc": "100 NV", "unlocked": u["balance"] >= 100},
            {"id": "trader", "title": "Трейдер", "desc": "Сделка", "unlocked": trades >= 1},
            {"id": "referrer", "title": "Реферер", "desc": "Друг", "unlocked": refs >= 1}]

@app.post("/api/lottery")
async def api_lottery(request: Request):
    user = auth(request); u = get_user(user["id"])
    if u["balance"] < CONFIG["lottery_cost"]: raise HTTPException(400, "Мало NV")
    add_balance(user["id"], -CONFIG["lottery_cost"]); log_tx(user["id"], None, CONFIG["lottery_cost"], "lottery_ticket")
    if random.random() < CONFIG["lottery_win_chance"]:
        add_balance(user["id"], CONFIG["lottery_prize"]); log_tx(None, user["id"], CONFIG["lottery_prize"], "lottery_win")
        return {"ok": True, "win": True, "amount": CONFIG["lottery_prize"]}
    return {"ok": True, "win": False, "amount": 0}

@app.get("/api/notifications")
async def api_notifications(request: Request):
    user = auth(request); rows = notifications.get(user["id"], [])[-20:]
    for n in rows: n["read"] = True
    return rows

@app.get("/api/today")
async def api_today(request: Request):
    user = auth(request); today = datetime.now(timezone.utc).date()
    def is_today(ts):
        try: return datetime.fromisoformat(ts).date() == today
        except Exception: return False
    bought = sum(t["amount"] for t in txs if t["to_id"] == user["id"] and t["type"] == "buy" and is_today(t["created_at"]))
    tx_count = len([t for t in txs if (t["from_id"] == user["id"] or t["to_id"] == user["id"]) and is_today(t["created_at"])])
    bonus = sum(t["amount"] for t in txs if t["to_id"] == user["id"] and "bonus" in t["type"] and is_today(t["created_at"]))
    return {"bought": bought, "tx": tx_count, "bonus": bonus}

# ===== STAKING =====
@app.post("/api/stake")
async def api_stake(request: Request):
    global stake_seq
    user = auth(request); body = await request.json()
    plan = body.get("plan"); amount = float(body.get("amount", 0))
    if plan not in CONFIG["staking_rates"]: raise HTTPException(400, "bad plan")
    if amount <= 0: raise HTTPException(400, "amount > 0")
    u = get_user(user["id"])
    if u["balance"] < amount: raise HTTPException(400, "Мало NV")
    rate = CONFIG["staking_rates"][plan]
    days = {"24h": 1, "7d": 7, "30d": 30}[plan]
    unlock = datetime.now(timezone.utc) + timedelta(days=days)
    u["balance"] -= amount
    stake_seq += 1
    stakes.append({"id": stake_seq, "user_id": user["id"], "amount": amount, "plan": plan,
                   "rate": rate, "reward": amount * rate, "unlock_at": unlock.isoformat(),
                   "created_at": datetime.now(timezone.utc).isoformat(), "claimed": False})
    log_tx(user["id"], None, amount, "stake_lock", plan)
    return {"ok": True, "id": stake_seq}

@app.get("/api/stakes/my")
async def api_my_stakes(request: Request):
    user = auth(request)
    rows = [s for s in stakes if s["user_id"] == user["id"]]
    now = datetime.now(timezone.utc)
    for s in rows:
        s["ready"] = (not s["claimed"]) and datetime.fromisoformat(s["unlock_at"]) <= now
    return list(reversed(rows[-20:]))

@app.post("/api/stake/claim")
async def api_stake_claim(request: Request):
    user = auth(request); sid = int((await request.json()).get("id", 0))
    s = next((x for x in stakes if x["id"] == sid and x["user_id"] == user["id"]), None)
    if not s: raise HTTPException(404, "not found")
    if s["claimed"]: raise HTTPException(400, "Уже забрано")
    if datetime.fromisoformat(s["unlock_at"]) > datetime.now(timezone.utc):
        raise HTTPException(400, "Ещё не разблокировано")
    s["claimed"] = True
    total = s["amount"] + s["reward"]
    add_balance(user["id"], total); log_tx(None, user["id"], total, "stake_claim")
    return {"ok": True, "total": total}

# ===== ROULETTE =====
ROULETTE = [
    {"mult": 0, "weight": 60}, {"mult": 0, "weight": 30}, {"mult": 0, "weight": 20},
    {"mult": 0, "weight": 15}, {"mult": 0, "weight": 10}, {"mult": 0, "weight": 8},
    {"mult": 0, "weight": 5}, {"mult": 0, "weight": 3},
    {"mult": 2, "weight": 5}, {"mult": 5, "weight": 1}, {"mult": 10, "weight": 0.2},
    {"mult": 0, "weight": 1},
]

@app.post("/api/roulette")
async def api_roulette(request: Request):
    user = auth(request); body = await request.json()
    bet = float(body.get("bet", 0))
    if bet <= 0: raise HTTPException(400, "bet > 0")
    u = get_user(user["id"])
    if u["balance"] < bet: raise HTTPException(400, "Мало NV")
    u["balance"] -= bet; log_tx(user["id"], None, bet, "roulette_bet")
    total_w = sum(x["weight"] for x in ROULETTE)
    r = random.uniform(0, total_w); acc = 0; idx = 0
    for i, x in enumerate(ROULETTE):
        acc += x["weight"]
        if r <= acc: idx = i; break
    win = ROULETTE[idx]["mult"]; prize = bet * win
    if prize > 0:
        u["balance"] += prize; log_tx(None, user["id"], prize, "roulette_win")
    return {"ok": True, "index": idx, "mult": win, "prize": prize, "win": win > 0}

# ===== FAQ =====
FAQ = [
    {"q": "Как купить NV?", "a": "Нажми «Купить NV» — бот создаст инвойс на Stars. После оплаты NV зачислятся."},
    {"q": "Как вывести TON?", "a": "Сначала /setaddr в боте, потом «Вывод TON». Минимум 3 NV."},
    {"q": "Почему вывод не приходит?", "a": "Заявка обрабатывается админом вручную, до 24ч."},
    {"q": "Как перевести другу?", "a": "Раздел «Перевод» — введи P2P-адрес NV-XXXXXX. Комиссия 0.5%."},
    {"q": "Что такое стейкинг?", "a": "Блокировка NV под 0.01–0.05% на срок."},
    {"q": "Как работает торговля?", "a": "Создай заявку, другой юзер примет её."},
    {"q": "Забыл PIN?", "a": "Напиши боту /resetpin."},
    {"q": "Не работает кнопка", "a": "Проверь интернет, перезайди. Если нет — админу."},
]

@app.get("/api/faq")
async def api_faq(): return FAQ

# ===== ADMIN PANEL API =====
@app.get("/api/admin/overview")
async def api_admin_overview(request: Request):
    auth_admin(request)
    online_cnt = sum(1 for t in online.values() if t > time.time() - 30)
    return {"users": len(users), "total_nv": sum(u["balance"] for u in users.values()),
            "txs": len(txs),
            "pending_withdrawals": len([w for w in withdrawals if w["status"] == "pending"]),
            "stakes": len([s for s in stakes if not s["claimed"]]),
            "online": online_cnt, "bans": len(CONFIG["bans"]),
            "config": {"buy_rate": CONFIG["buy_rate"], "withdraw_rate": CONFIG["withdraw_rate"],
                       "min_withdraw": CONFIG["min_withdraw"], "daily_bonus": CONFIG["daily_bonus"]},
            "flags": CONFIG["flags"]}

@app.get("/api/admin/users")
async def api_admin_users(request: Request):
    auth_admin(request)
    rows = sorted(users.values(), key=lambda u: u["balance"], reverse=True)
    return [{"user_id": u["user_id"], "username": u["username"], "balance": u["balance"],
             "p2p_address": u["p2p_address"], "ton_address": u["ton_address"],
             "banned": is_banned(u["user_id"]), "pin_set": u["pin"] is not None,
             "lang": u["lang"], "created_at": u["created_at"].isoformat()} for u in rows[:100]]

@app.post("/api/admin/balance")
async def api_admin_balance(request: Request):
    auth_admin(request); body = await request.json()
    uid = int(body.get("user_id")); amount = float(body.get("amount"))
    ensure_user(uid, ""); add_balance(uid, amount)
    log_tx(None, uid, amount, "admin_grant" if amount > 0 else "admin_deduct")
    await notify_bot(uid, f"💎 Админ изменил баланс на {amount:+.4f} NV")
    return {"ok": True}

@app.post("/api/admin/rate")
async def api_admin_rate(request: Request):
    auth_admin(request); body = await request.json()
    key = body.get("key"); val = float(body.get("value"))
    if key == "buy": CONFIG["buy_rate"] = val
    elif key == "withdraw": CONFIG["withdraw_rate"] = val
    elif key == "min_withdraw": CONFIG["min_withdraw"] = val
    elif key == "daily_bonus": CONFIG["daily_bonus"] = val
    else: raise HTTPException(400, "bad key")
    return {"ok": True}

@app.post("/api/admin/flag")
async def api_admin_flag(request: Request):
    auth_admin(request); body = await request.json()
    key = body.get("key"); val = bool(body.get("value"))
    if key not in CONFIG["flags"]: raise HTTPException(400, "bad flag")
    CONFIG["flags"][key] = val
    return {"ok": True}

@app.post("/api/admin/ban")
async def api_admin_ban(request: Request):
    auth_admin(request); body = await request.json()
    uid = int(body.get("user_id")); hours = float(body.get("hours", 0)); reason = body.get("reason", "")
    ensure_user(uid, "")
    CONFIG["bans"][uid] = {"until": None if hours == 0 else time.time() + hours * 3600, "reason": reason}
    await notify_bot(uid, f"🚫 Бан. Причина: {reason}")
    return {"ok": True}

@app.post("/api/admin/unban")
async def api_admin_unban(request: Request):
    auth_admin(request); uid = int((await request.json()).get("user_id"))
    CONFIG["bans"].pop(uid, None)
    return {"ok": True}

@app.get("/api/admin/withdrawals")
async def api_admin_withdrawals(request: Request):
    auth_admin(request); return list(reversed(withdrawals[-50:]))

@app.post("/api/admin/withdraw/approve")
async def api_admin_w_approve(request: Request):
    auth_admin(request); wid = int((await request.json()).get("id"))
    w = next((x for x in withdrawals if x["id"] == wid and x["status"] == "pending"), None)
    if not w: raise HTTPException(404, "not found")
    w["status"] = "sent"
    notify(w["user_id"], "Вывод выполнен", f"{w['amount']:.4f} NV")
    await notify_bot(w["user_id"], f"✅ Вывод {w['amount']:.4f} NV → TON")
    return {"ok": True}

@app.post("/api/admin/withdraw/reject")
async def api_admin_w_reject(request: Request):
    auth_admin(request); wid = int((await request.json()).get("id"))
    w = next((x for x in withdrawals if x["id"] == wid and x["status"] == "pending"), None)
    if not w: raise HTTPException(404, "not found")
    w["status"] = "rejected"
    add_balance(w["user_id"], w["amount"])
    log_tx(None, w["user_id"], w["amount"], "withdraw_refund")
    await notify_bot(w["user_id"], "❌ Заявка на вывод отклонена. NV возвращены.")
    return {"ok": True}

@app.post("/api/admin/promo")
async def api_admin_promo(request: Request):
    auth_admin(request); body = await request.json()
    code = str(body.get("code", "")).upper()
    if not code: raise HTTPException(400, "code")
    CONFIG["promocodes"][code] = {"amount": float(body.get("amount", 0)),
                                   "uses": 0, "max_uses": int(body.get("max_uses", 1))}
    return {"ok": True}

@app.delete("/api/admin/promo/{code}")
async def api_admin_promo_del(code: str, request: Request):
    auth_admin(request); CONFIG["promocodes"].pop(code.upper(), None)
    return {"ok": True}

@app.get("/api/admin/promos")
async def api_admin_promos(request: Request):
    auth_admin(request)
    return [{"code": k, **v} for k, v in CONFIG["promocodes"].items()]

@app.post("/api/admin/broadcast")
async def api_admin_broadcast(request: Request):
    auth_admin(request); text = (await request.json()).get("text", "")
    if not text: raise HTTPException(400, "text")
    sent = 0
    for u in users.values():
        try: await bot.send_message(u["user_id"], text); sent += 1
        except Exception: pass
    return {"ok": True, "sent": sent}

@app.post("/api/admin/give_all")
async def api_admin_give_all(request: Request):
    auth_admin(request); amount = float((await request.json()).get("amount", 0))
    for u in users.values(): u["balance"] += amount
    return {"ok": True, "count": len(users)}

@app.get("/api/admin/logs")
async def api_admin_logs(request: Request):
    auth_admin(request); return list(reversed(txs[-50:]))

@app.get("/api/admin/export")
async def api_admin_export(request: Request):
    auth_admin(request)
    data = {"users": [{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in u.items()} for u in users.values()],
            "txs": txs, "orders": orders, "withdrawals": withdrawals, "stakes": stakes}
    buf = io.BytesIO(json.dumps(data, default=str, ensure_ascii=False, indent=2).encode())
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/json",
                             headers={"Content-Disposition": "attachment; filename=nova_export.json"})

@app.post("/api/redeem")
async def api_redeem(request: Request):
    user = auth(request); code = str((await request.json()).get("code", "")).upper()
    p = CONFIG["promocodes"].get(code)
    if not p: raise HTTPException(404, "Промокод не найден")
    if p["uses"] >= p["max_uses"]: raise HTTPException(400, "Промокод исчерпан")
    p["uses"] += 1
    add_balance(user["id"], p["amount"]); log_tx(None, user["id"], p["amount"], "promo_" + code)
    return {"ok": True, "amount": p["amount"]}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server:app", host="0.0.0.0", port=PORT, reload=False)
