import asyncio
import hashlib
import hmac
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup,
    KeyboardButton, WebAppInfo,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from mystars_faas import MyStarsClient, verify_webhook_signature

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
MYSTARS_API_KEY = os.environ.get("MYSTARS_API_KEY")
# Чем платим MyStars за выдачу: "usdt_ton" — USDT в сети TON, "ton" — GRAM.
# Библиотека принимает только эти два значения, третьего нет.
MYSTARS_PAY_CURRENCY = os.environ.get("MYSTARS_PAY_CURRENCY", "usdt_ton")
CRYPTOBOT_API_TOKEN = os.environ.get("CRYPTOBOT_API_TOKEN")
CRYPTO_API = "https://pay.crypt.bot/api"

# xRocket Pay — основной приём крипты. Ключ даёт доступ к балансу приложения,
# поэтому только в переменных Render, никогда в код и не в чат.
XROCKET_API_KEY = os.environ.get("XROCKET_API_KEY", "")
XROCKET_WEBHOOK_SECRET = os.environ.get("XROCKET_WEBHOOK_SECRET", "")
XROCKET_API = "https://pay.xrocket.exchange"
XROCKET_CURRENCY = os.environ.get("XROCKET_CURRENCY", "USDT")
CARD_NUMBER = os.environ.get("CARD_NUMBER", "2204 3212 6487 2797")
SBP_PHONE = os.environ.get("SBP_PHONE", "+79145475641")
BANK_NAME = os.environ.get("BANK_NAME", "ОЗОН БАНК")
SUPPORT_USERNAME = os.environ.get("SUPPORT_USERNAME", "Fatty_Jerry")
WEBHOOK_HOST = os.environ.get("WEBHOOK_URL", "https://mybot-w3ie.onrender.com")
WEBHOOK_PATH = "/webhook"
WEBHOOK_URL = f"{WEBHOOK_HOST}{WEBHOOK_PATH}"
ORDERS_FILE = os.environ.get("ORDERS_FILE", "orders.json")
# Постоянное хранилище заказов. На бесплатном Render диск стирается при каждом
# перезапуске, поэтому копия уезжает в приватный gist на GitHub.
# Нужен только GIST_TOKEN — сам gist найдётся или создастся автоматически.
GIST_TOKEN = os.environ.get("GIST_TOKEN", "")
GIST_ID = os.environ.get("GIST_ID", "")
GIST_DESCRIPTION = "GG Store orders"
GIST_FILENAME = "orders.json"
MARKUP = 1.08

# Курс закупки V-Bucks: рублей за 1$. Поменяй под свой — цены пересчитаются сами.
USD_RUB = 85

# Рабочие часы магазина (показываются клиенту)
WORK_HOURS = "10:00–23:00 по хабаровскому времени (UTC+10)"
KHV_TZ = timezone(timedelta(hours=10))
WORK_START, WORK_END = 10, 23


def is_working_now() -> bool:
    """Открыт ли магазин прямо сейчас (по хабаровскому времени)."""
    return WORK_START <= datetime.now(KHV_TZ).hour < WORK_END


def profile_strings() -> tuple[str, str, str]:
    """Возвращает (имя, короткое описание, описание) под текущее время.

    Открыто — просто имя магазина, без пометок.
    Закрыто — к имени добавляется «🔴 Закрыто», и заполняются описания.
    """
    if is_working_now():
        # В рабочее время — ничего лишнего: просто имя магазина.
        name = BOT_BASE_NAME
        short = ""  # пустая строка убирает короткое описание
        desc = (
            f"Пополняем игры и Telegram: Steam, Brawl Stars, Roblox, PUBG, Fortnite, "
            f"а также Telegram Stars и Premium.\n\n"
            f"Выбрал → оплатил → получил. Пароль не нужен, только ID или @username.\n\n"
            f"🕐 График: {WORK_HOURS}. Заказы выдаём в течение 15–60 минут."
        )
    else:
        # В нерабочее — предупреждаем, чтобы клиент не ждал молча.
        name = f"{BOT_BASE_NAME} 🔴 Закрыто"
        short = f"🔴 Закрыто · работаем {WORK_START}:00–{WORK_END}:00 по Хабаровску"
        desc = (
            f"🔴 Сейчас закрыто. Заказ можно оформить и оплатить — "
            f"выдадим первым делом утром.\n\n"
            f"Пополняем игры и Telegram: Steam, Brawl Stars, Roblox, PUBG, Fortnite, "
            f"а также Telegram Stars и Premium.\n\n"
            f"Выбрал → оплатил → получил. Пароль не нужен, только ID или @username.\n\n"
            f"🕐 График: {WORK_HOURS}."
        )
    return name[:64], short[:120], desc[:512]


_last_profile_state = None


async def apply_profile_status(force: bool = False) -> None:
    """Меняет имя и описания бота, если сменилось «открыто/закрыто»."""
    global _last_profile_state
    state = is_working_now()
    if not force and state == _last_profile_state:
        return
    name, short, desc = profile_strings()
    try:
        await bot.set_my_name(name=name)
        await bot.set_my_short_description(short_description=short)
        await bot.set_my_description(description=desc)
        _last_profile_state = state
        print(f"PROFILE: {'открыто' if state else 'закрыто'} → {name}", flush=True)
    except Exception as e:
        print(f"PROFILE UPDATE ERROR: {type(e).__name__}: {e}", flush=True)


async def profile_watcher() -> None:
    """Раз в 5 минут проверяет время и обновляет статус в шапке."""
    await asyncio.sleep(10)
    while True:
        try:
            await apply_profile_status()
        except Exception as e:
            print(f"PROFILE WATCHER ERROR: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(300)


def hours_note() -> str:
    """Строка про график: днём одна, ночью другая."""
    if is_working_now():
        return f"🕐 Работаем: {WORK_HOURS}"
    return (
        f"🌙 Сейчас нерабочее время. Работаем: {WORK_HOURS} — "
        "заказ выдадим первым делом с утра."
    )


def rub(usd: float) -> int:
    """Цена в рублях из долларовой цены Epic."""
    return int(round(usd * USD_RUB))


# Пакеты V-Bucks: (код, название, цена в долларах)
FN_PACKS = [
    ("400", "400 V-Bucks", 3.99),
    ("1000", "1000 V-Bucks", 8.99),
    ("2800", "2800 V-Bucks (+9%)", 22.99),
    ("5000", "5000 V-Bucks (+22%)", 36.99),
    ("13500", "13500 V-Bucks (+35%)", 89.99),
]
MYSTARS_WEBHOOK_SECRET = os.environ.get("MYSTARS_WEBHOOK_SECRET", "")
STORE_NAME = os.environ.get("STORE_NAME", "GG Store")
# Базовое имя бота — к нему добавляется 🟢/🔴 по расписанию
BOT_BASE_NAME = os.environ.get("BOT_BASE_NAME", STORE_NAME)
# Закупочная цена Premium на 1 месяц (MyStars его не выдаёт — оформляем вручную).
# Меняется через переменную окружения PREMIUM_1M_PRICE, код трогать не надо.
PREMIUM_1M_PRICE = int(os.environ.get("PREMIUM_1M_PRICE", "249"))

IMG_START = "https://i.postimg.cc/5tfxG0Hc/2fa672f70adfa4324dc62e2ae2bcda11-5a46cdcc-bfb8-48d9-aeb7-3a0445200be4.jpg"
IMG_FAQ = "https://i.postimg.cc/YqmY2XdC/4b239577cddbb360dcedd6207f4c68b8-ec44a4f4-5483-4920-b3f7-32a558f3828e-(1).jpg"
IMG_SUPPORT = "https://i.postimg.cc/vDRyvHR0/a11739c0852ceb2aea176641b5e16530-35001b19-88e8-40b6-8a07-cc216ae28d52.jpg"
IMG_BRAWL = "https://i.postimg.cc/h42HmMCX/BS-Icon.webp"
IMG_STEAM = "https://i.postimg.cc/FzzCG5P9/9a558ccddb72eda578ab6150c2ed2110.png"
IMG_STARS = "https://i.postimg.cc/h43KnSR8/bf0290f4408d86d43307f23fb2577c86.jpg"
IMG_ROBLOX = "https://i.postimg.cc/0NfqBvCY/464853807c6f0421632c7ee19e2a9ec9afef7aa9.jpg"
IMG_PUBG = "https://i.postimg.cc/nrsbrDf3/5060874429f424d0a89c5ccd2b116abf.jpg"
IMG_FORTNITE = "https://i.postimg.cc/MKLMcvc9/113072c-LHm-KW2D8p-AHE2-XZGAFw-Prx9eap-Jl-Oirbr-Es-HEy7oveip52Ln-Gr-Ve-I1u-K3ZEn-Q-e-CGVqhnr-Td7e-Dw.jpg"

# ★ Картинка-баннер для вкладки Telegram.
# Картинка-баннер раздела Telegram (замени ссылку на свою при необходимости).
IMG_TELEGRAM = "https://i.postimg.cc/FzL0CfQJ/e3b73816fdd89fe8e0c7be72888ed719.png"

# ★ Большой FAQ. Отправляется отдельным сообщением под картинкой —
#   в подпись к фото больше 1024 символов Telegram не пустит.
FAQ_TEXT = (
    "<b>1. Как сделать заказ?</b>\n"
    "🛒 Каталог → выбираешь товар → присылаешь логин, ID или @username → выбираешь способ оплаты → переводишь сумму → жмёшь «Проверить оплату». Дальше заказ встаёт в очередь, а ты получаешь номер и статус.\n\n"

    "<b>2. Сколько ждать?</b>\n"
    "Заказы обрабатываются в порядке очереди. Обычно это от 15 минут до 1 часа в рабочее время. Работаем с 10:00 до 23:00 по хабаровскому времени (UTC+10) — заказы, оформленные позже, выдаём первыми с утра. Как только товар выдан, бот пришлёт сообщение. Срок вышел — напиши в поддержку, разберёмся.\n\n"

    "<b>3. Почему покупать именно у нас?</b>\n"
    "Цены ниже официальных магазинов — работаем напрямую с поставщиками, без посредников. Ничего устанавливать и регистрировать не нужно: прислал ник — получил товар.\n\n"

    "<b>4. Какие гарантии, что не обманете?</b>\n"
    "Заказ не закрывается, пока ты сам не подтвердишь, что всё пришло. Не пришло — возвращаем полную стоимость или выдаём замену. У каждого заказа есть номер и статус, история хранится и не пропадает.\n\n"

    "<b>5. Как понять, что вы настоящие?</b>\n"
    "Смотри отзывы и скриншоты выдачи в канале и чате — их оставляют реальные клиенты. Мы никогда не пишем первыми с просьбой «доплатить» и не кидаем ссылки на сторонние сайты.\n\n"

    "<b>6. Вы просите пароль от аккаунта?</b>\n"
    "Нет и ещё раз нет. Для игр нужен только логин, ID или тег, для Telegram — @username. Пароль не запрашиваем никогда. Если кто-то просит его от имени магазина — это мошенники.\n\n"

    "<b>7. Что можно купить?</b>\n"
    "🔥 Brawl Stars · 🎮 Steam · 🟥 Roblox · 🔫 PUBG Mobile · 🎯 Fortnite V-Bucks · ✈️ Telegram Stars и Premium · 🎬 услуги БАРМАФ Studio.\n\n"

    "<b>8. Оплатил, а товар не пришёл. Что делать?</b>\n"
    "Напиши в поддержку номер заказа. Проверим статус: либо довыдадим, либо вернём деньги. Без «подождите ещё неделю».\n\n"

    "<b>9. Какие способы оплаты?</b>\n"
    "Карта, СБП и криптокошелёк (USDT). После перевода жмёшь «Проверить оплату» — платёж проверяется, и заказ встаёт в очередь.\n\n"

    "<b>10. Можно вернуть деньги?</b>\n"
    "Да, если заказ ещё не выполнен. После зачисления товара на аккаунт вернуть его невозможно — предупреждаем об этом заранее.\n\n"

    "<b>11. Ошибся в нике — что теперь?</b>\n"
    "Проверяй внимательно до оплаты. Если заказ ещё не выдан — пиши в поддержку сразу, успеем поменять получателя.\n\n"

    "<b>12. Заказы идут в выходные?</b>\n"
    "Да, и в субботу, и в воскресенье — по тем же рабочим часам, 10:00–23:00 по хабаровскому времени.\n\n"

    "<b>13. V-Bucks для Fortnite — как выдаёте?</b>\n"
    "Кодом подарочной карты Epic. Важно: регион аккаунта должен совпадать с регионом карты, иначе код не активируется. Если сомневаешься — напиши в поддержку до оплаты, подскажем.\n\n"

    "Не нашёл ответ? Жми 🆘 <b>Поддержка</b> — разберёмся."
)



CATALOG = {
    "brawl": {
        "title": "Brawl Stars", "img": IMG_BRAWL,
        "caption": "🔥 <b>Brawl Stars</b>\n\nВыбери товар:",
        "items": [
            ("30", "💎 30 гемов - 109₽", "30 гемов", 109),
            ("80", "💎 80 гемов - 269₽", "80 гемов", 269),
            ("170", "💎 170 гемов - 549₽", "170 гемов", 549),
            ("360", "💎 360 гемов - 1099₽", "360 гемов", 1099),
            ("950", "💎 950 гемов - 2699₽", "950 гемов", 2699),
            ("2000", "💎 2000 гемов - 5499₽", "2000 гемов", 5499),
        ],
    },
    "steam": {
        "title": "Steam", "img": IMG_STEAM,
        "caption": "🎮 <b>Steam</b>\n\nВыбери сумму:",
        "items": [
            ("100", "💵 100₽", "100₽", 100),
            ("200", "💵 200₽", "200₽", 200),
            ("500", "💵 500₽", "500₽", 500),
            ("1000", "💵 1000₽", "1000₽", 1000),
            ("custom", "✍️ Своя сумма", None, None),
        ],
    },
    "roblox": {
        "title": "Roblox", "img": IMG_ROBLOX,
        "caption": "🟥 <b>Roblox</b>\n\nВыбери товар:",
        "items": [
            ("80", "🪙 80 Robux - 119₽", "80 Robux", 119),
            ("400", "🪙 400 Robux - 539₽", "400 Robux", 539),
            ("800", "🪙 800 Robux - 1080₽", "800 Robux", 1080),
            ("1200", "🪙 1200 Robux - 1290₽", "1200 Robux", 1290),
            ("1700", "🪙 1700 Robux - 2150₽", "1700 Robux", 2150),
            ("3150", "🪙 3150 Robux - 2990₽", "3150 Robux", 2990),
            ("4500", "🪙 4500 Robux - 5600₽", "4500 Robux", 5600),
            ("10000", "🪙 10000 Robux - 11390₽", "10000 Robux", 11390),
            ("22500", "🪙 22500 Robux - 22990₽", "22500 Robux", 22990),
        ],
    },
    "pubg": {
        "title": "PUBG Mobile", "img": IMG_PUBG,
        "caption": "🔫 <b>PUBG Mobile</b>\n\nВыбери товар:",
        "items": [
            ("60", "💵 60 UC - 99₽", "60 UC", 99),
            ("325", "💵 325 UC - 449₽", "325 UC", 449),
            ("660", "💵 660 UC - 899₽", "660 UC", 899),
            ("1800", "💵 1800 UC - 2290₽", "1800 UC", 2290),
            ("3850", "💵 3850 UC - 4490₽", "3850 UC", 4490),
            ("8100", "💵 8100 UC - 8990₽", "8100 UC", 8990),
        ],
    },
    # Fortnite V-Bucks. Выдача РУЧНАЯ: коды подарочных карт Epic, регион обязателен.
    "fortnite": {
        "title": "Fortnite", "img": IMG_FORTNITE,
        "caption": "🎯 <b>Fortnite · V-Bucks</b>\n\nВыбери пакет:",
        "items": [
            (code, f"💠 {name} — {int(rub(usd) * MARKUP)}₽", name, rub(usd))
            for code, name, usd in FN_PACKS
        ],
    },
    "stars": {
        "title": "Telegram Stars", "img": IMG_STARS,
        "caption": "⭐ <b>Telegram Stars</b>\n\nВыбери количество:",
        "items": [
            ("100", "⭐ 100 звезд - 150₽", "100 звезд", 150),
            ("200", "⭐ 200 звезд - 300₽", "200 звезд", 300),
            ("500", "⭐ 500 звезд - 750₽", "500 звезд", 750),
            ("1000", "⭐ 1000 звезд - 1500₽", "1000 звезд", 1500),
        ],
    },
    # ★ НОВОЕ: Telegram Premium. Цена в последнем числе — БАЗОВАЯ, наценка 8% прибавится сама.
    "tgprem": {
        "title": "Telegram Premium", "img": IMG_TELEGRAM,
        "caption": "💎 <b>Telegram Premium</b>",
        "items": [
            ("1m", "💎 1 месяц", "Premium на 1 месяц", PREMIUM_1M_PRICE),
            ("3m", "💎 3 месяца", "Premium на 3 месяца", 549),
            ("12m", "💎 12 месяцев", "Premium на 12 месяцев", 1899),
        ],
    },
}


# ============================================================
#  📖 FAQ КАК ОТДЕЛЬНАЯ СТРАНИЦА (Telegram Mini App)
#  Открывается внутри Telegram в отдельном окне —
#  чат не засоряется длинным текстом.
# ============================================================

FAQ_URL = f"{WEBHOOK_HOST}/faq"

FAQ_PAGE = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>GG Store — FAQ</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  *{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent}
  body{
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
    background:#0e1117;color:#e6e9ef;line-height:1.62;
    padding:0 0 44px;font-size:15px;
    -webkit-font-smoothing:antialiased;
  }
  .wrap{max-width:640px;margin:0 auto;padding:0 16px}
  .hero{position:relative;overflow:hidden;border-radius:0 0 28px 28px;margin-bottom:22px}
  .hero img{width:100%;height:190px;object-fit:cover;display:block;opacity:.85}
  .hero-grad{position:absolute;inset:0;background:linear-gradient(180deg,rgba(14,17,23,.15) 0%,rgba(14,17,23,.75) 55%,#0e1117 100%)}
  .hero-text{position:absolute;left:20px;right:20px;bottom:18px}
  .hero-text h1{font-size:23px;font-weight:800;letter-spacing:-.4px;line-height:1.25}
  .hero-text p{font-size:13px;color:#a9b3c2;margin-top:5px}
  .badge{display:inline-block;background:linear-gradient(135deg,#6d5efc,#3b82f6);color:#fff;
    font-size:11px;font-weight:700;letter-spacing:.6px;text-transform:uppercase;
    padding:4px 11px;border-radius:100px;margin-bottom:9px}

  .card{background:#161a23;border:1px solid #222836;border-radius:18px;padding:17px 18px;margin-bottom:12px}
  .card h2{font-size:16px;font-weight:700;margin-bottom:11px;display:flex;align-items:center;gap:9px}
  .card h2 .ico{font-size:19px}
  .card p{color:#c3cbd8;margin-bottom:9px}
  .card p:last-child{margin-bottom:0}
  .muted{color:#8b95a5;font-size:13.5px}

  .steps{list-style:none;counter-reset:s}
  .steps li{counter-increment:s;position:relative;padding-left:38px;margin-bottom:13px;color:#c3cbd8}
  .steps li:last-child{margin-bottom:0}
  .steps li::before{content:counter(s);position:absolute;left:0;top:1px;
    width:25px;height:25px;border-radius:50%;background:#232a3a;color:#8fa3ff;
    font-size:12.5px;font-weight:700;display:flex;align-items:center;justify-content:center}
  .steps b{color:#fff;font-weight:600}

  table{width:100%;border-collapse:collapse;font-size:13.5px;margin-top:4px}
  th,td{text-align:left;padding:9px 8px;border-bottom:1px solid #222836;vertical-align:top}
  th{color:#8b95a5;font-weight:600;font-size:11.5px;text-transform:uppercase;letter-spacing:.5px}
  td{color:#c3cbd8}
  tr:last-child td{border-bottom:none}
  td b{color:#fff}

  code{background:#232a3a;color:#9db4ff;padding:2px 7px;border-radius:6px;
    font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;word-break:break-all}

  .warn{background:rgba(255,176,32,.09);border:1px solid rgba(255,176,32,.28);
    border-radius:14px;padding:13px 15px;margin-bottom:12px}
  .warn b{color:#ffc75e}
  .warn p{color:#dcc9a4;font-size:13.5px}

  .ok{background:rgba(52,199,123,.09);border:1px solid rgba(52,199,123,.26);
    border-radius:14px;padding:13px 15px;margin-bottom:12px}
  .ok p{color:#a8dcc0;font-size:13.5px}
  .ok b{color:#5ee79b}

  details{background:#161a23;border:1px solid #222836;border-radius:16px;
    padding:0;margin-bottom:10px;overflow:hidden}
  summary{padding:15px 18px;font-weight:650;font-size:14.5px;cursor:pointer;
    list-style:none;display:flex;justify-content:space-between;align-items:center;gap:12px}
  summary::-webkit-details-marker{display:none}
  summary::after{content:"＋";color:#6d7c96;font-weight:400;font-size:17px;flex-shrink:0}
  details[open] summary::after{content:"−"}
  details[open] summary{border-bottom:1px solid #222836}
  .d-body{padding:14px 18px 16px;color:#c3cbd8;font-size:14px}
  .d-body p{margin-bottom:9px}
  .d-body p:last-child{margin-bottom:0}

  .support{text-align:center;background:linear-gradient(135deg,#1a1f2e,#1d1630);
    border:1px solid #2b3348;border-radius:20px;padding:22px 18px;margin-top:20px}
  .support h3{font-size:16px;margin-bottom:7px}
  .support p{color:#9aa4b2;font-size:13.5px;margin-bottom:15px}
  .btn{display:block;background:linear-gradient(135deg,#6d5efc,#3b82f6);color:#fff;
    text-decoration:none;font-weight:700;font-size:14.5px;padding:14px;border-radius:14px;
    transition:transform .12s}
  .btn:active{transform:scale(.97)}
  .foot{text-align:center;color:#5d6879;font-size:12px;margin-top:22px;line-height:1.7}
  .close{display:block;width:100%;margin-top:12px;background:#1d2330;color:#9aa4b2;
    border:none;font-size:14px;font-weight:600;padding:13px;border-radius:14px;cursor:pointer}
  .close:active{background:#252c3c}
</style>
</head>
<body>

<div class="hero">
  <img src="{img_faq}" alt="">
  <div class="hero-grad"></div>
  <div class="hero-text">
    <span class="badge">{store}</span>
    <h1>Частые вопросы</h1>
    <p>Заказы, оплата, выдача — всё в одном месте</p>
  </div>
</div>

<div class="wrap">

  <div class="ok">
    <p><b>График работы:</b> {hours}. Заказы, поступившие ночью, выдаём первыми делом с утра.</p>
  </div>

  <div class="card">
    <h2><span class="ico">🛒</span> Как сделать заказ</h2>
    <ol class="steps">
      <li><b>Открой каталог.</b> Нажми «🛒 Каталог» внизу и выбери игру или сервис.</li>
      <li><b>Выбери товар.</b> Пакеты отличаются количеством валюты, цена указана сразу.</li>
      <li><b>Пришли данные.</b> Бот попросит ID, тег игрока или @username — то, куда зачислять.</li>
      <li><b>Оплати.</b> Выбери карту, СБП или крипту и переведи сумму.</li>
      <li><b>Получи товар.</b> Как только оплата подтверждена, бот пришлёт сообщение сюда же в чат.</li>
    </ol>
  </div>

  <div class="card">
    <h2><span class="ico">💳</span> Способы оплаты</h2>
    <table>
      <tr><th>Способ</th><th>Как проходит</th></tr>
      <tr><td><b>Карта</b></td><td>Перевод на карту. После отправки нажми «Проверить оплату» — подтвердим вручную.</td></tr>
      <tr><td><b>СБП</b></td><td>Перевод по номеру телефона. Дальше так же — подтверждаем вручную.</td></tr>
      <tr><td><b>Крипта</b></td><td>Бот сразу создаёт счёт на точную сумму. Оплата засчитывается автоматически.</td></tr>
    </table>
    <p class="muted" style="margin-top:11px">Сумма к оплате всегда фиксированная — та, что показал бот. Округлять или досылать ничего не нужно.</p>
  </div>

  <div class="warn">
    <p><b>Важно про ручную оплату.</b> При переводе на карту или СБП обязательно нажми кнопку «Проверить оплату» после перевода. Без этого бот не узнает, что деньги пришли, и заказ останется в ожидании.</p>
  </div>

  <div class="card">
    <h2><span class="ico">⚡</span> Сколько ждать</h2>
    <p>Обычно <b>15–60 минут</b> в рабочее время. Заказы идут в порядке очереди — чем раньше оформил, тем раньше получил.</p>
    <p>Если заказ пришёл позже {hours_short} — выдача утром следующим днём, первым делом.</p>
    <p class="muted">Товар выдаётся вручную, поэтому в час пик очередь может быть дольше. Мы не пропадаем — как выдадим, придёт сообщение.</p>
  </div>

  <div class="card">
    <h2><span class="ico">🎯</span> Что прислать по каждой игре</h2>
    <table>
      <tr><th>Товар</th><th>Что нужно</th></tr>
      <tr><td><b>Brawl Stars</b></td><td>Тег игрока: <code>#2PP0LRQ8</code> — решётка и 8–9 символов. Найти в профиле игры.</td></tr>
      <tr><td><b>PUBG Mobile</b></td><td>Числовой ID из профиля (только цифры, не ник).</td></tr>
      <tr><td><b>Steam</b></td><td>Ссылка на профиль или логин аккаунта.</td></tr>
      <tr><td><b>Roblox</b></td><td>Ник аккаунта или подарочная карта — уточняется в описании товара.</td></tr>
      <tr><td><b>Fortnite</b></td><td>Только подарочная карта с кодом. Регион карты должен совпадать с регионом аккаунта.</td></tr>
      <tr><td><b>Telegram Stars</b></td><td>Только @username — без ссылок и номеров.</td></tr>
      <tr><td><b>Telegram Premium</b></td><td>Только @username. Пароль не нужен.</td></tr>
    </table>
  </div>

  <details open>
    <summary>Где взять тег в Brawl Stars</summary>
    <div class="d-body">
      <p>Открой игру → нажми на свой аватар в левом верхнем углу → под ником будет тег вида <code>#ABC123XYZ</code>.</p>
      <p>Копируй его целиком, вместе с решёткой. Если решётки нет — ничего страшного, бот добавит сам.</p>
      <p><b>Внимание:</b> тег — это не ник. Ник вроде «ProPlayer2010» не подойдёт, нужны именно символы после решётки.</p>
    </div>
  </details>

  <details>
    <summary>Где взять ID в PUBG Mobile</summary>
    <div class="d-body">
      <p>Открой игру → нажми на иконку профиля слева → под ником будет строка из цифр. Это и есть ID.</p>
      <p>Иногда его называют «Character ID». Нужны только цифры, обычно 9–10 знаков.</p>
      <p>Проверь, что копируешь именно из профиля, а не из ника в лобби.</p>
    </div>
  </details>

  <details>
    <summary>Почему нельзя пополнить по нику</summary>
    <div class="d-body">
      <p>У большинства игр ник не уникален — двух игроков с одинаковым ником может быть сколько угодно. Поэтому пополнение идёт по уникальному идентификатору: тегу, ID или @username.</p>
      <p>Именно поэтому в боте у каждой игры своё поле — не перепутай, куда что вставлять.</p>
    </div>
  </details>

  <div class="card">
    <h2><span class="ico">🔐</span> Безопасность аккаунта</h2>
    <p><b>Мы никогда не просим пароль, код из SMS или доступ к почте.</b> Для пополнения нужен только публичный идентификатор: тег, ID или @username.</p>
    <p>Если кто-то в Telegram пишет тебе от имени магазина и просит пароль — это мошенник. Пиши сразу в поддержку по контакту из бота.</p>
  </div>

  <div class="warn">
    <p><b>Регион имеет значение.</b> Подарочные карты (Roblox, Fortnite, Steam) привязаны к региону. Карта одного региона может не активироваться в аккаунте другого. Если не уверен — спроси в поддержке до оплаты.</p>
  </div>

  <details>
    <summary>Ошибся в ID или теге — что делать</summary>
    <div class="d-body">
      <p>Напиши в поддержку <b>сразу</b>, не дожидаясь выдачи. Пока заказ не выполнен, данные обычно можно исправить.</p>
      <p>Если товар уже зачислен на чужой аккаунт — вернуть его невозможно, ни мы, ни поставщик этого сделать не можем. Поэтому проверяй данные перед отправкой.</p>
    </div>
  </details>

  <details>
    <summary>Что если товара нет в наличии</summary>
    <div class="d-body">
      <p>Мы сразу напишем в чат и предложим два варианта: подождать поступления или вернуть деньги.</p>
      <p>Возврат делаем тем же способом, которым была оплата: на карту, по СБП или в крипте.</p>
    </div>
  </details>

  <details>
    <summary>Возврат денег</summary>
    <div class="d-body">
      <p>Возврат возможен, если товар ещё не выдан: нет в наличии, заказ не удалось выполнить, оплата пришла дважды.</p>
      <p>Если товар уже зачислен на аккаунт — возврат невозможен, это правило любого магазина цифровых товаров.</p>
      <p>Деньги возвращаем в течение 24 часов после согласования.</p>
    </div>
  </details>

  <details>
    <summary>Как узнать статус заказа</summary>
    <div class="d-body">
      <p>Бот присылает сообщение на каждом этапе: заказ создан → оплата подтверждена → товар выдан.</p>
      <p>Если сообщений давно нет — напиши в поддержку и укажи номер заказа из первого сообщения.</p>
    </div>
  </details>

  <details>
    <summary>Почему цены ниже официальных</summary>
    <div class="d-body">
      <p>Мы работаем напрямую с поставщиками цифровых товаров, без посредников и без наценки магазина-перепродавца.</p>
      <p>Из-за этого же цена может меняться вслед за курсом — актуальная цена всегда та, что показана в боте на момент заказа.</p>
    </div>
  </details>

  <details>
    <summary>Не пришло сообщение после оплаты</summary>
    <div class="d-body">
      <p>Подожди 2–3 минуты. При оплате криптой подтверждение иногда занимает до пары минут.</p>
      <p>Если дольше — нажми «Проверить оплату» ещё раз. Если и это не помогло, напиши в поддержку: приложи сумму, способ оплаты и время перевода.</p>
    </div>
  </details>

  <div class="support">
    <h3>Не нашёл ответ?</h3>
    <p>Напиши нам — разберёмся вместе.</p>
    <a class="btn" href="https://t.me/{support}">💬 Написать в поддержку</a>
    <button class="close" onclick="tgClose()">Закрыть</button>
  </div>

  <div class="foot">
    {store} · ответы на частые вопросы<br>
    График: {hours}
  </div>

</div>

<script>
  function tgClose(){
    if (window.Telegram && Telegram.WebApp) { Telegram.WebApp.close(); }
    else { window.history.back(); }
  }
  try {
    if (window.Telegram && Telegram.WebApp) {
      Telegram.WebApp.ready();
      Telegram.WebApp.expand();
      if (Telegram.WebApp.setHeaderColor) Telegram.WebApp.setHeaderColor('#0e1117');
      if (Telegram.WebApp.setBackgroundColor) Telegram.WebApp.setBackgroundColor('#0e1117');
    }
  } catch (e) {}
  document.querySelectorAll('details').forEach(function(d){
    d.addEventListener('toggle', function(){
      if (d.open) {
        document.querySelectorAll('details').forEach(function(o){
          if (o !== d) o.open = false;
        });
      }
    });
  });
</script>
</body>
</html>
"""


def render_faq_page() -> str:
    """Подставляет актуальные данные в страницу FAQ."""
    return (
        FAQ_PAGE
        .replace("{img_faq}", IMG_FAQ)
        .replace("{store}", STORE_NAME)
        .replace("{hours_short}", "23:00")
        .replace("{hours}", WORK_HOURS)
        .replace("{support}", SUPPORT_USERNAME)
    )


bot = Bot(token=TOKEN)
dp = Dispatcher()
client = MyStarsClient.production(MYSTARS_API_KEY) if MYSTARS_API_KEY else None


class AdminStates(StatesGroup):
    waiting_code = State()


class BuyStates(StatesGroup):
    waiting_for_id = State()
    waiting_for_amount = State()


# MyStars выдаёт Premium только на 3, 6 или 12 месяцев.
# Всё остальное оформляется вручную — заказ создаётся, но в поставщик не уходит.
def needs_manual_premium(order: dict) -> bool:
    return order.get("game") == "tgprem" and order.get("months") not in (3, 6, 12)


def esc(t) -> str:
    """Экранирование текста, который вставляется в HTML-сообщение."""
    return (str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def valid_username(login: str) -> bool:
    """Простая проверка юзернейма Telegram: 5–32 символа, буквы/цифры/подчёркивания."""
    import re
    return bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", login))


def load_orders():
    try:
        with open(ORDERS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"ORDERS: локальный файл не прочитался — {type(e).__name__}: {e}", flush=True)
        return {}


_orders_version = 0      # сколько раз менялись заказы
_orders_synced = 0       # до какой версии данные уже в облаке


def save_orders():
    """Пишет локальную копию и помечает данные к отправке в облако."""
    global _orders_version
    try:
        with open(ORDERS_FILE, "w", encoding="utf-8") as f:
            json.dump(orders, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"ORDERS: локально не записалось — {type(e).__name__}: {e}", flush=True)
    _orders_version += 1


orders = load_orders()


def _gist_headers():
    return {
        "Authorization": f"Bearer {GIST_TOKEN}",
        "Accept": "application/vnd.github+json",
    }


async def gist_resolve_id() -> str:
    """Находит наше хранилище среди гистов или создаёт новое."""
    global GIST_ID
    if GIST_ID:
        return GIST_ID
    if not GIST_TOKEN:
        return ""
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(
                "https://api.github.com/gists?per_page=100",
                headers=_gist_headers(),
                timeout=aiohttp.ClientTimeout(total=20),
            ) as r:
                data = await r.json()
            if isinstance(data, list):
                for g in data:
                    if g.get("description") == GIST_DESCRIPTION:
                        GIST_ID = g["id"]
                        print(f"ORDERS: хранилище найдено ({GIST_ID})", flush=True)
                        return GIST_ID
            else:
                print(f"ORDERS: GitHub не отдал список — {data}", flush=True)
                return ""
            async with s.post(
                "https://api.github.com/gists",
                headers=_gist_headers(),
                json={
                    "description": GIST_DESCRIPTION,
                    "public": False,
                    "files": {GIST_FILENAME: {"content": "{}"}},
                },
                timeout=aiohttp.ClientTimeout(total=20),
            ) as r:
                data = await r.json()
        if data.get("id"):
            GIST_ID = data["id"]
            print(f"ORDERS: хранилище создано ({GIST_ID})", flush=True)
            return GIST_ID
        print(f"ORDERS: создать хранилище не вышло — {data}", flush=True)
    except Exception as e:
        print(f"ORDERS: сеть до GitHub подвела — {type(e).__name__}: {e}", flush=True)
    return ""


async def gist_pull() -> dict:
    gid = await gist_resolve_id()
    if not gid:
        return {}
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(
                f"https://api.github.com/gists/{gid}",
                headers=_gist_headers(),
                timeout=aiohttp.ClientTimeout(total=20),
            ) as r:
                data = await r.json()
        content = (data.get("files") or {}).get(GIST_FILENAME, {}).get("content") or ""
        return json.loads(content) if content.strip() else {}
    except Exception as e:
        print(f"ORDERS: из облака не забралось — {type(e).__name__}: {e}", flush=True)
        return {}


async def gist_push() -> bool:
    gid = await gist_resolve_id()
    if not gid:
        return False
    try:
        async with aiohttp.ClientSession() as s:
            async with s.patch(
                f"https://api.github.com/gists/{gid}",
                headers=_gist_headers(),
                json={"files": {GIST_FILENAME: {"content": json.dumps(orders, ensure_ascii=False, indent=2)}}},
                timeout=aiohttp.ClientTimeout(total=25),
            ) as r:
                return r.status == 200
    except Exception as e:
        print(f"ORDERS: в облако не ушло — {type(e).__name__}: {e}", flush=True)
        return False


async def orders_startup_sync() -> None:
    """Поднимает заказы из облака на старте. Локальные не теряются при слиянии."""
    global _orders_synced
    if not GIST_TOKEN:
        print("ORDERS: облако не настроено — при перезапуске заказы пропадут", flush=True)
        return
    remote = await gist_pull()
    if remote:
        merged = dict(remote)
        for k, v in orders.items():
            merged.setdefault(k, v)
        orders.clear()
        orders.update(merged)
        print(f"ORDERS: поднято {len(orders)} заказов из облака", flush=True)
    save_orders()
    _orders_synced = _orders_version - 1


async def orders_sync_loop() -> None:
    """Раз в 5 секунд отправляет изменения в облако, если они есть."""
    global _orders_synced
    await asyncio.sleep(5)
    while True:
        try:
            if GIST_TOKEN and _orders_version != _orders_synced:
                version = _orders_version
                if await gist_push():
                    _orders_synced = version
                else:
                    _orders_synced = max(_orders_synced, version - 1)
        except Exception as e:
            print(f"ORDERS SYNC ERROR: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(5)


def main_reply_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🛒 Каталог"), KeyboardButton(text="❓ FAQ", web_app=WebAppInfo(url=FAQ_URL))],
            [KeyboardButton(text="ℹ️ О нас"), KeyboardButton(text="🆘 Поддержка")],
        ],
        resize_keyboard=True,
    )


def catalog_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔥 Brawl Stars", callback_data="brawl"), InlineKeyboardButton(text="🎮 Steam", callback_data="steam")],
        [InlineKeyboardButton(text="🟥 Roblox", callback_data="roblox"), InlineKeyboardButton(text="🔫 PUBG", callback_data="pubg")],
        [InlineKeyboardButton(text="🎯 Fortnite", callback_data="fortnite")],
        [InlineKeyboardButton(text="✈️ Telegram", callback_data="telegram")],
        [InlineKeyboardButton(text="🎭 БАРМАФ Studio", callback_data="ai_studio")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_main")],
    ])


def game_keyboard(game):
    items = CATALOG[game]["items"]
    rows = []
    for i in range(0, len(items), 2):
        row = []
        for key, text, _, _ in items[i:i + 2]:
            cb = "steam_custom" if key == "custom" else f"buy_{game}_{key}"
            row.append(InlineKeyboardButton(text=text, callback_data=cb))
        rows.append(row)
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_catalog")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def telegram_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⭐ Звёзды", callback_data="stars"),
         InlineKeyboardButton(text="💎 Premium", callback_data="tgprem")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_catalog")],
    ])


def tg_premium_keyboard():
    rows = []
    for key, label, _name, base in CATALOG["tgprem"]["items"]:
        rows.append([InlineKeyboardButton(
            text=f"{label} — {int(base * MARKUP)}₽",
            callback_data=f"buy_tgprem_{key}",
        )])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="telegram")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def safe_delete(message):
    try:
        await message.delete()
    except Exception:
        pass


async def send_card(message, img, text, markup=None):
    try:
        await message.answer_photo(photo=img, caption=text, reply_markup=markup, parse_mode="HTML")
    except Exception:
        await message.answer(text, reply_markup=markup, parse_mode="HTML")


async def get_user_order(callback, oid):
    order = orders.get(oid)
    if not order or order["user_id"] != callback.from_user.id:
        await callback.answer("Заказ не найден", show_alert=True)
        return None
    return order


async def mark_paid(oid, method):
    order = orders.get(oid)
    if not order or order["status"] != "new":
        return
    order["status"] = "paid"
    order["paid_via"] = method
    save_orders()
    await bot.send_message(order["user_id"], f"✅ <b>Оплата получена!</b>\n\nЗаказ встал в очередь. Обычно выдаём за 15–60 минут в рабочее время ({WORK_HOURS}). Если заказ пришёл позже — выдам первым делом с утра и пришлю сообщение сюда.", parse_mode="HTML")
    await bot.send_message(
        ADMIN_ID,
        f"💰 <b>Оплачен заказ {oid}</b> ({method})\nТовар: {order['name']}\nЛогин/ID: {order['login']}\nСумма: {order['price']}₽",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🏁 Выдать заказ", callback_data=f"admin_fulfil_{oid}")]
        ]),
        parse_mode="HTML",
    )


def pretty_time(iso: str) -> str:
    """ISO-время из API → «16.12, 18:01 (по хабаровскому)». Если не разобрать — как есть."""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(KHV_TZ)
        return dt.strftime("%d.%m, %H:%M") + " (по хабаровскому)"
    except Exception:
        return iso


def currency_label(code: str) -> str:
    """Как называть валюту закупки админу. Клиенту эти названия не показываем."""
    return "GRAM (TON)" if code == "ton" else "USDT в сети TON"


def rub_to_usdt(rub: int) -> float:
    """Рубли в USDT с округлением ВВЕРХ до сотых — чтобы курс никогда не съедал маржу."""
    usdt = rub / USD_RUB
    return round(int(usdt * 100 + 1) / 100, 2)


async def xrocket_api(path, *, method="GET", body=None):
    """Запрос к xRocket Pay. Возвращает (http_status, ответ_или_None)."""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.request(
                method,
                f"{XROCKET_API}{path}",
                json=body,
                headers={"Rocket-Pay-Key": XROCKET_API_KEY},
                timeout=aiohttp.ClientTimeout(total=25),
            ) as resp:
                status = resp.status
                text = await resp.text()
    except Exception as e:
        return 0, {"error": f"{type(e).__name__}: {e}"}
    try:
        return status, json.loads(text)
    except Exception:
        return status, {"raw": text[:300]}


async def create_xrocket_invoice(order):
    """Счёт xRocket Pay. Валюта только крипта — рубли пересчитываем по USD_RUB."""
    amount = rub_to_usdt(order["price"])
    payload = {
        "numPayments": 1,
        "currency": XROCKET_CURRENCY,
        "amount": amount,
        "description": f"Заказ {order['id']} · {order['name']}",
        "payload": str(order["id"]),
        "expiredIn": 3600,
        "commentsEnabled": False,
    }
    status, data = await xrocket_api("/tg-invoices", method="POST", body=payload)
    if not data or not data.get("success"):
        print(f"XROCKET CREATE FAIL {order['id']} HTTP {status}: {data}", flush=True)
        await notify_admin_invoice_error(order, status, data)
        return None
    return data.get("data")


async def notify_admin_invoice_error(order, status, data):
    """Пишет админу точную причину, чтобы не искать в логах."""
    if not ADMIN_ID:
        return
    hints = {
        401: "Ключ не передан или пустой.",
        403: "Ключ не подходит — скорее всего взят не из приложения Rocket Pay.",
        400: "API не принял параметры — обычно это валюта или сумма.",
        404: "Приложение Rocket Pay не найдено.",
    }
    hint = hints.get(status, "Смотри текст ответа ниже.")
    try:
        await bot.send_message(
            ADMIN_ID,
            f"⚠️ <b>xRocket не создал счёт</b>\n\n"
            f"HTTP: <b>{status}</b>\n"
            f"Причина: {hint}\n\n"
            f"Ответ API:\n<code>{json.dumps(data, ensure_ascii=False)[:600]}</code>\n\n"
            f"Заказ {order['id']}, {order['price']}₽, {order.get('name', '')}",
            parse_mode="HTML",
        )
    except Exception as e:
        print(f"ADMIN NOTIFY ERROR: {e}", flush=True)


async def xrocket_invoice_status(invoice_id):
    """Статус счёта: active / paid / partially_paid / expired / cancelled."""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{XROCKET_API}/tg-invoices/{invoice_id}",
                headers={"Rocket-Pay-Key": XROCKET_API_KEY},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                data = await resp.json()
        return (data.get("data") or {}).get("status")
    except Exception as e:
        print(f"XROCKET STATUS ERROR {invoice_id}: {type(e).__name__}: {e}", flush=True)
        return None


def xrocket_signature_ok(raw, signature, timestamp):
    """Подпись xRocket: HMAC-SHA256(secret, "{Signature-Timestamp}.{raw body}") в hex."""
    if not signature or not timestamp or not XROCKET_WEBHOOK_SECRET:
        return False
    message = f"{timestamp}.".encode() + raw
    expected = hmac.new(XROCKET_WEBHOOK_SECRET.encode(), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


async def create_crypto_invoice(order):
    payload = {
        "currency_type": "fiat",
        "fiat": "RUB",
        "accepted_assets": "USDT",
        "amount": str(order["price"]),
        "description": f"Заказ {order['id']}",
        "payload": order["id"],
        "expires_in": 3600,
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(
            "https://pay.crypt.bot/api/createInvoice",
            json=payload,
            headers={"Crypto-Pay-API-Token": CRYPTOBOT_API_TOKEN},
        ) as resp:
            data = await resp.json()
    if not data.get("ok"):
        print(f"CRYPTOBOT ERROR {order['id']}: {data}", flush=True)
        return None
    return data["result"]


def crypto_signature_ok(raw, signature):
    if not signature or not CRYPTOBOT_API_TOKEN:
        return False
    secret = hashlib.sha256(CRYPTOBOT_API_TOKEN.encode()).digest()
    expected = hmac.new(secret, raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


@dp.message(Command("xrtest"))
async def xrocket_diag(message: types.Message):
    """Самопроверка подключения к xRocket. Только для админа."""
    if message.from_user.id != ADMIN_ID:
        return
    key = XROCKET_API_KEY or ""
    shown = f"{key[:6]}…{key[-4:]}" if len(key) > 12 else ("пустой" if not key else "слишком короткий")
    lines = [f"🔑 Ключ: <code>{shown}</code> (длина {len(key)})", ""]

    if not key:
        lines.append("❌ Ключ не задан в Render — счёт создать нельзя.")
        await message.answer("\n".join(lines), parse_mode="HTML")
        return

    # 1. Приложение
    status, data = await xrocket_api("/app/info")
    if status == 200 and data and data.get("success"):
        info = data.get("data") or {}
        name = info.get("name") or info.get("appName") or "—"
        lines.append(f"✅ Приложение: <b>{name}</b>")
        balances = info.get("balances") or info.get("accounts") or []
        if balances:
            lines.append("Балансы:")
            for b in balances[:6]:
                if isinstance(b, dict):
                    lines.append(f"   • {b.get('currency')}: {b.get('balance') or b.get('amount')}")
    else:
        lines.append(f"❌ Приложение: HTTP {status}")
        lines.append(f"<code>{json.dumps(data, ensure_ascii=False)[:300]}</code>")
        lines.append("")
        lines.append("Ключ взят не из приложения Rocket Pay — создай там и скопируй заново.")
        await message.answer("\n".join(lines), parse_mode="HTML")
        return

    # 2. Валюта
    status, data = await xrocket_api("/currencies/available")
    usdt = None
    if status == 200 and data and data.get("success"):
        for c in (data.get("data") or {}).get("results", []):
            if c.get("currency") == XROCKET_CURRENCY:
                usdt = c
                break
    if usdt:
        lines.append(f"✅ {XROCKET_CURRENCY} доступен, минимум счёта: {usdt.get('minInvoice')}")
    else:
        lines.append(f"⚠️ {XROCKET_CURRENCY} в списке не найден")

    # 3. Пробный счёт на минимальную сумму
    probe = {
        "numPayments": 1,
        "currency": XROCKET_CURRENCY,
        "amount": 1.77,
        "description": "Проверка подключения",
        "payload": "diag",
        "expiredIn": 300,
    }
    status, data = await xrocket_api("/tg-invoices", method="POST", body=probe)
    lines.append("")
    if status in (200, 201) and data and data.get("success"):
        inv = data.get("data") or {}
        lines.append(f"✅ Счёт создаётся: id {inv.get('id')}")
        lines.append(f"Ссылка: {inv.get('link')}")
        st, _ = await xrocket_api(f"/tg-invoices/{inv.get('id')}", method="DELETE")
        lines.append(f"Тестовый счёт отменён (HTTP {st})")
    else:
        lines.append(f"❌ Счёт НЕ создаётся: HTTP {status}")
        lines.append(f"<code>{json.dumps(data, ensure_ascii=False)[:500]}</code>")

    await message.answer("\n".join(lines), parse_mode="HTML")


MS_STATUS = {
    "awaiting_payment": "⏳ Ждёт оплаты — деньги ещё не дошли",
    "received": "📥 Платёж получен",
    "paid": "✅ Оплачен, обрабатывается",
    "reserved": "✅ Оплачен, обрабатывается",
    "swapping": "🔄 Меняет валюту",
    "funding": "🔄 Готовит оплату",
    "purchasing": "🛒 Покупает звёзды",
    "fulfilling": "📤 Отправляет звёзды",
    "completed": "🎉 ГОТОВО — звёзды отправлены",
    "delivered": "🎉 ГОТОВО — звёзды отправлены",
    "failed": "❌ Ошибка — деньги вернут",
    "reversed": "↩️ Возврат — деньги идут обратно",
    "expired": "⌛ Время вышло — деньги вернут",
    "held": "⏸ Приостановлен",
    "cancelled": "🚫 Отменён",
}


@dp.message(Command("check"))
async def check_order(message: types.Message):
    """Статус заказа MyStars: /check номер_заказа"""
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer(
            "Напиши номер заказа после команды.\n\n"
            "Например:\n<code>/check 6cccdbf7-f76f-4bc2-87c1-8b14d4a6175e</code>",
            parse_mode="HTML",
        )
        return
    oid = parts[1].strip()
    if not client:
        await message.answer("❌ MYSTARS_API_KEY не задан")
        return
    note = await message.answer("⏳ Спрашиваю у MyStars...")
    try:
        order = await asyncio.to_thread(client.get_order, oid)
    except Exception as e:
        await note.edit_text(
            f"❌ Не нашёл такой заказ\n\n"
            f"{type(e).__name__}: {e}\n\n"
            f"Проверь, что номер скопирован целиком."
        )
        return

    human = MS_STATUS.get(order.status, order.status)
    lines = [
        f"🧾 <b>Заказ {oid[:8]}…</b>",
        "",
        f"Статус: <b>{human}</b>",
    ]
    if getattr(order, "quantity", None):
        lines.append(f"Звёзд: {order.quantity}")
    if getattr(order, "recipient", None):
        lines.append(f"Получатель: @{order.recipient}")
    if getattr(order, "price", None):
        lines.append(f"Сумма: {order.price}")

    st = order.status
    if st in ("completed", "delivered"):
        lines += ["", "Всё сделано. Проверь звёзды в профиле Telegram."]
    elif st in ("expired", "reversed", "failed"):
        lines += ["", "Заказ не прошёл. Деньги MyStars вернёт автоматически."]
        lines += ["Сделай новый: <code>/stars ник 100</code>"]
    elif st == "awaiting_payment":
        lines += ["", "Деньги пока не дошли. Обычно 1–5 минут.",
                  "Если прошло больше 15 — проверь комментарий в переводе."]

    await note.edit_text("\n".join(lines), parse_mode="HTML")


@dp.message(Command("stars"))
async def admin_stars(message: types.Message):
    """Ручной заказ звёзд: /stars ник 100
    Показывает точную сумму, адрес и комментарий. Для теста и ручной выдачи."""
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) < 3:
        await message.answer(
            "Как пользоваться:\n\n"
            "<code>/stars ник 100</code>\n\n"
            "Например: <code>/stars fatty_jerry 100</code>",
            parse_mode="HTML",
        )
        return
    login = parts[1].lstrip("@")
    try:
        qty = int(parts[2])
    except ValueError:
        await message.answer("Количество звёзд должно быть числом, например 100")
        return
    if not client:
        await message.answer("❌ MYSTARS_API_KEY не задан в Render")
        return

    note = await message.answer("⏳ Создаю заказ в MyStars...")
    try:
        res = await asyncio.to_thread(
            client.create_order,
            type="stars",
            recipient=login,
            quantity=qty,
            payment_currency=MYSTARS_PAY_CURRENCY,
        )
    except Exception as e:
        await note.edit_text(f"❌ MyStars не принял заказ\n{type(e).__name__}: {e}")
        return

    pay = res.payment
    if not pay:
        await note.edit_text(f"Заказ создан, но платить нечего. Статус: {res.status}")
        return

    fee_line = ""
    if pay.fee and pay.fee.processing_fee:
        fee_line = (
            f"Из них комиссия сети: {pay.fee.processing_fee} USDT\n"
            f"<i>(уже включена в сумму выше — отдельно доплачивать не надо)</i>\n"
        )
    deadline = pretty_time(res.expires_at) if getattr(res, "expires_at", None) else "—"

    await note.edit_text(
        f"⭐ <b>{qty} звёзд для @{login}</b>\n\n"
        f"<b>СКОЛЬКО ОТПРАВИТЬ:</b>\n"
        f"<code>{pay.amount}</code> USDT\n\n"
        f"<b>КУДА (адрес):</b>\n"
        f"<code>{pay.pay_to_address}</code>\n\n"
        f"<b>КОММЕНТАРИЙ (обязательно!):</b>\n"
        f"<code>{pay.memo}</code>\n\n"
        f"{fee_line}"
        f"Сеть: TON\n"
        f"Оплатить до: {deadline}\n\n"
        f"═══\n"
        f"Без комментария деньги вернутся.\n"
        f"После перевода звёзды придут сами за 2–5 минут.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📋 Скопировать адрес", callback_data=f"cp_addr_{res.order_id}"),
        ]]),
    )
    # сохраняем адрес для кнопки копирования
    cache_order_payment(res.order_id, pay)


def cache_order_payment(order_id, pay):
    if not hasattr(bot, "_pay_cache"):
        bot._pay_cache = {}
    bot._pay_cache[str(order_id)] = (pay.pay_to_address, pay.memo, str(pay.amount))


@dp.callback_query(F.data.startswith("cp_addr_"))
async def copy_address(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True)
        return
    oid = callback.data.removeprefix("cp_addr_")
    data = getattr(bot, "_pay_cache", {}).get(oid)
    if not data:
        await callback.answer("Данные потерялись — сделай /stars заново", show_alert=True)
        return
    addr, memo, amount = data
    await callback.answer("Отправляю на копирование...")
    await callback.message.answer(
        f"<code>{addr}</code>\n\n"
        f"<code>{memo}</code>\n\n"
        f"Сумма: <code>{amount}</code> USDT",
        parse_mode="HTML",
    )


@dp.message(Command("prices"))
async def admin_prices(message: types.Message):
    """Закупка у MyStars против цен в каталоге. Только для админа."""
    if message.from_user.id != ADMIN_ID:
        return
    if not client:
        await message.answer("❌ MYSTARS_API_KEY не задан — закупку не узнать.")
        return
    note = await message.answer("⏳ Запрашиваю закупку у MyStars...")
    lines = []
    try:
        batch = await asyncio.to_thread(
            client.get_pricing_batch,
            quantities=[100, 200, 500, 1000],
            payment_currency=MYSTARS_PAY_CURRENCY,
        )
        for q in batch.quotes:
            lines.append(f"⭐ {q.quantity} звёзд — <b>{q.amount}</b> {currency_label(batch.currency)}")
        if getattr(batch, "usdt_per_ton", None):
            lines.append(f"<i>курс: 1 TON = {batch.usdt_per_ton} USDT</i>")
    except Exception as e:
        lines.append(f"⚠️ Звёзды: {type(e).__name__}: {e}")
    for months in (3, 12):
        try:
            quote = await asyncio.to_thread(
                client.get_pricing,
                type="premium",
                months=months,
                payment_currency=MYSTARS_PAY_CURRENCY,
            )
            lines.append(f"💎 Premium {months} мес — <b>{quote.amount}</b> {currency_label(quote.currency)}")
        except Exception as e:
            lines.append(f"⚠️ Premium {months} мес: {type(e).__name__}: {e}")
    catalog = "\n".join(
        f"⭐ {qty} звёзд — {price}₽" for qty, price in ((100, 150), (200, 300), (500, 750), (1000, 1500))
    )
    await note.edit_text(
        "📊 <b>Закупка у MyStars</b>\n\n"
        + "\n".join(lines)
        + "\n\n──────────────\n\n<b>Цены в каталоге:</b>\n"
        + catalog
        + "\n\nСравни: если закупка дороже цены каталога — заказ убыточный.",
        parse_mode="HTML",
    )


@dp.message(Command("start"))
async def start(message: types.Message):
    welcome_text = (
        f"👋 <b>Добро пожаловать в {STORE_NAME}!</b>\n\n"
        "Пополняем игры и Telegram без нервов: выбрал → оплатил → получил.\n\n"
        "🎮 Steam · 🔥 Brawl Stars · 🟥 Roblox · 🔫 PUBG · 🎯 Fortnite\n"
        "✈️ Telegram Stars и 💎 Premium\n"
        "🎭 БАРМАФ Studio — музыка, фото и видео\n\n"
        "⚡ Заказы идут в порядке очереди, обычно 15–60 минут\n"
        f"{hours_note()}\n"
        "💳 Оплата: карта, СБП, крипта\n"
        "🛡 Без паролей и без риска для аккаунта\n\n"
        "Выбирай, что нужно 👇"
    )
    await send_card(message, IMG_START, welcome_text, main_reply_keyboard())


@dp.message(F.text == "ℹ️ О нас")
async def about_us(message: types.Message):
    about_text = (
        f"ℹ️ <b>О {STORE_NAME}</b>\n\n"
        f"Добро пожаловать в {STORE_NAME}! Мы — команда энтузиастов, которая делает пополнение игровых аккаунтов максимально быстрым, удобным и безопасным.\n\n"
        "Почему выбирают нас?\n"
        f"⚡ <b>Скорость:</b> Обрабатываем заказы в порядке очереди — обычно 15–60 минут в рабочее время.\n🕐 <b>График:</b> {WORK_HOURS}\n"
        "🛡 <b>Безопасность:</b> Работаем только через проверенные каналы, чтобы твой аккаунт не попал под бан.\n"
        "💎 <b>Выгодные цены:</b> Наши цены ниже официальных магазинов.\n"
        "🤝 <b>Поддержка:</b> Всегда на связи и готовы помочь с любым вопросом.\n\n"
        "Мы постоянно развиваемся и добавляем новые игры и сервисы. Спасибо, что выбираешь нас! 🚀"
    )
    await send_card(message, IMG_START, about_text)


@dp.message(F.text == "❓ FAQ")
async def faq_reply(message: types.Message):
    """Открывает FAQ отдельной страницей — чат не засоряется."""
    await send_card(
        message, IMG_FAQ,
        "❓ <b>Частые вопросы</b>\n\n"
        "Всё о заказах, оплате и выдаче — на отдельной странице. "
        "Открывается прямо здесь, в Telegram 👇",
    )
    await message.answer(
        "Нажми кнопку ниже:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="📖 Открыть FAQ",
                web_app=WebAppInfo(url=FAQ_URL),
            )
        ]]),
    )


@dp.message(Command("faq"))
async def faq_command(message: types.Message):
    await faq_reply(message)


@dp.message(F.text == "🆘 Поддержка")
async def support_reply(message: types.Message):
    text = (
        f"🆘 <b>Поддержка</b>\n\n"
        f"Если у тебя возникли вопросы, напиши нам:\n👉 @{SUPPORT_USERNAME}\n\n"
        f"🕐 <b>График:</b> {WORK_HOURS}\n"
        "Отвечаем в рабочее время, обычно в течение 15–30 минут. "
        "Заказы, оплаченные ночью, выдаём первыми с утра."
    )
    await send_card(message, IMG_SUPPORT, text)


@dp.message(F.text == "🛒 Каталог")
async def catalog_reply(message: types.Message):
    await message.answer("🛒 Выбери игру или сервис из каталога:", reply_markup=catalog_keyboard())


# ============================================================
#  ✈️ ВКЛАДКА TELEGRAM — Звёзды + Premium
#  ★ Эти два хендлера стоят ВЫШЕ общего game_menu —
#    иначе общий перехватит кнопку tgprem. Порядок не менять!
# ============================================================

@dp.callback_query(F.data == "telegram")
async def telegram_menu(callback: types.CallbackQuery):
    await callback.answer()
    await safe_delete(callback.message)
    text = (
        "✈️ <b>Telegram</b>\n\n"
        "⭐ <b>Звёзды</b> — пополнение баланса на свой аккаунт\n"
        "💎 <b>Premium</b> — подписка на 3 или 12 месяцев\n\n"
        "Что нужно?"
    )
    await send_card(callback.message, IMG_TELEGRAM, text, telegram_keyboard())


@dp.callback_query(F.data == "tgprem")
async def premium_menu(callback: types.CallbackQuery):
    await callback.answer()
    await safe_delete(callback.message)
    lines = [
        "💎 <b>Telegram Premium</b>\n",
        "Подписка оформляется на твой аккаунт — пароль вводить не нужно, только @username.\n",
        "Выбери срок:\n",
    ]
    for _key, label, _name, base in CATALOG["tgprem"]["items"]:
        lines.append(f"• {label} — <b>{int(base * MARKUP)}₽</b>")
    lines.append("\n<i>На 3 и 12 месяцев оформляем автоматически, на 1 месяц — "
                 "вручную, обычно в течение часа.</i>")
    text = "\n".join(lines)
    # ВАЖНО: тут БЕЗ картинки — обычный текст
    await callback.message.answer(text, reply_markup=tg_premium_keyboard(), parse_mode="HTML")


@dp.callback_query(F.data.in_(list(CATALOG)))
async def game_menu(callback: types.CallbackQuery):
    await callback.answer()
    await safe_delete(callback.message)
    game = CATALOG[callback.data]
    await send_card(callback.message, game["img"], game["caption"], game_keyboard(callback.data))


@dp.callback_query(F.data == "ai_studio")
async def ai_studio_menu(callback: types.CallbackQuery):
    await callback.answer()
    await safe_delete(callback.message)
    text = (
        "🎭 <b>БАРМАФ Studio</b>\n\n"
        "Творческая мастерская на базе нейросетей. Берём то, что обычно заказывают "
        "у продакшена: только быстрее и без лишних согласований.\n\n"
        "──────────────\n\n"
        "🎵 <b>Музыка</b>\n"
        "Треки, биты и звуковое оформление. Подберём настроение и сделаем под твой стиль.\n\n"
        "🖼 <b>Фото</b>\n"
        "Обработка и стилизация снимков, генерация арта по описанию. Аватарки, обложки, постеры.\n\n"
        "🎬 <b>Видео</b>\n"
        "Ролики для канала и Reels, оживление фотографий, монтаж с нуля.\n\n"
        "──────────────\n\n"
        "📩 <b>Заказать:</b> @barmaf_khv\n\n"
        "Напиши менеджеру, что хочешь получить, — обсудим идею, сроки и стоимость. "
        "Можно прислать примеры, на которые стоит ориентироваться."
    )
    await callback.message.answer(
        text,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_catalog")]
        ]),
    )


@dp.callback_query(F.data == "back_to_catalog")
async def back_to_catalog(callback: types.CallbackQuery):
    await callback.answer()
    await safe_delete(callback.message)
    await callback.message.answer("🛒 Выбери игру или сервис из каталога:", reply_markup=catalog_keyboard())


@dp.callback_query(F.data == "back_to_main")
async def back_to_main(callback: types.CallbackQuery):
    await callback.answer()
    await safe_delete(callback.message)
    await callback.message.answer("Главное меню:", reply_markup=main_reply_keyboard())


@dp.callback_query(F.data.startswith("buy_"))
async def item_chosen(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    _, game, key = callback.data.split("_")
    item = next((i for i in CATALOG[game]["items"] if i[0] == key), None)
    if not item:
        return
    _, _, name, price = item
    await safe_delete(callback.message)

    final_price = int(price * MARKUP)
    display_name = f"{CATALOG[game]['title']} ({name})"
    await state.update_data(name=display_name, price=final_price, game=game,
                            stars=int(key) if game == "stars" else None,
                            months=int(key[:-1]) if game == "tgprem" else None)

    if game in ("stars", "tgprem"):
        prompt = "Введи юзернейм Telegram (без @):"
    elif game == "fortnite":
        prompt = ("Введи e-mail или ник аккаунта Epic Games, куда зачислить V-Bucks.\n"
                  "⚠️ Регион аккаунта должен совпадать с регионом карты, иначе код не активируется.")
    elif game == "brawl":
        prompt = ("Введи свой <b>Player Tag</b> из игры — он начинается с # и выглядит так: <code>#2PP0JCVV9</code>\n\n"
                  "Где найти: открой Brawl Stars → нажми на свой аватар в левом верхнем углу → тег будет под ником.\n\n"
                  "⚠️ <b>Важно:</b> аккаунт должен быть привязан к Supercell ID. Без привязки гемы не дойдут — "
                  "проверь заранее в настройках игры.\n\n"
                  "⏱ Гемы приходят в течение 30 минут после оплаты.")
    elif game == "pubg":
        prompt = ("Введи свой <b>Player ID</b> из PUBG Mobile — это число из 9–11 цифр.\n\n"
                  "Где найти: открой игру → вкладка «Профиль» → под ником будет ID.")
    elif game == "roblox":
        prompt = ("🎁 <b>Roblox продаётся подарочным кодом.</b>\n\n"
                  "Код придёт сюда в чат после оплаты — активируешь его сам на <b>roblox.com/redeem</b>.\n"
                  "Номинал карты зачисляется в Robux автоматически, по валюте твоего аккаунта.\n\n"
                  "Напиши <b>регион своего аккаунта Roblox</b> (например: RU, KZ, TR, US) — "
                  "нужно, чтобы подобрать подходящую карту.")
    elif game == "steam":
        prompt = ("Введи <b>ссылку на профиль Steam</b> или свой логин.\n\n"
                  "Где найти: Steam → наведи на своё имя → «Профиль» → скопируй адрес из строки браузера.")
    else:
        prompt = "Введи свой логин/ID:"
    await callback.message.answer(
        f"Ты выбрал <b>{esc(display_name)}</b>.\nК оплате: <b>{final_price}₽</b>.\n\n{prompt}",
        parse_mode="HTML",
    )
    await state.set_state(BuyStates.waiting_for_id)


@dp.callback_query(F.data == "steam_custom")
async def steam_custom(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await safe_delete(callback.message)
    await callback.message.answer("Введи сумму пополнения Steam (только цифры):")
    await state.set_state(BuyStates.waiting_for_amount)


@dp.message(BuyStates.waiting_for_amount)
async def process_custom_amount(message: types.Message, state: FSMContext):
    if not message.text or not message.text.isdigit():
        await message.answer("❌ Введи только цифры.")
        return
    amount = int(message.text)
    final_price = int(amount * MARKUP)
    await state.update_data(name=f"Steam ({amount}₽)", price=final_price, game="steam", stars=None)
    await message.answer(f"Ты выбрал Steam {amount}₽. К оплате: {final_price}₽.\nВведи логин Steam:")
    await state.set_state(BuyStates.waiting_for_id)


@dp.message(BuyStates.waiting_for_id)
async def process_id(message: types.Message, state: FSMContext):
    if not message.text:
        await message.answer("Пожалуйста, отправь логин или ID текстовым сообщением.")
        return

    login = message.text.strip().lstrip("@")
    data = await state.get_data()
    game = data["game"]

    # Проверку получателя через MyStars делаем только для звёзд.
    # Premium пока идёт вручную — MyStars его ещё не отдаёт.
    if game == "stars":
        msg = await message.answer("⏳ Проверяю юзернейм...")
        if not client:
            await msg.edit_text("❌ Ошибка: API-ключ MyStars не настроен.")
            return
        try:
            check = await asyncio.to_thread(client.check_recipient, login, type="stars")
        except Exception as e:
            print(f"MYSTARS CHECK ERROR {login}: {type(e).__name__}: {e}", flush=True)
            await msg.edit_text("❌ Ошибка проверки юзернейма. Попробуй позже.")
            return
        print(f"MYSTARS CHECK {login}: eligible={check.eligible} msg={check.telegram_message}", flush=True)
        if not check.eligible:
            await msg.edit_text(f"❌ {check.telegram_message}\nПроверь написание юзернейма.")
            return
        await safe_delete(msg)

    if game == "tgprem":
        if not client and data.get("months") in (3, 6, 12):
            await message.answer("❌ Ошибка: API-ключ MyStars не настроен.")
            return
        if data.get("months") not in (3, 6, 12):
            # 1 месяц MyStars не выдаёт — проверяем юзернейм сами, без запроса к ним.
            if not valid_username(login):
                await message.answer(
                    "❌ Юзернейм выглядит неправильно.\n"
                    "Нужно 5–32 символа: латинские буквы, цифры и подчёркивание, "
                    "начинается с буквы. Пример: <code>ivan_petrov</code>",
                    parse_mode="HTML",
                )
                return
        else:
            msg = await message.answer("⏳ Проверяю аккаунт...")
            try:
                check = await asyncio.to_thread(client.check_recipient, login, type="premium", months=data.get("months"))
            except Exception as e:
                print(f"MYSTARS PREMIUM CHECK ERROR {login}: {type(e).__name__}: {e}", flush=True)
                await msg.edit_text("❌ Ошибка проверки аккаунта. Попробуй позже.")
                return
            if not check.eligible:
                await msg.edit_text(f"❌ {check.telegram_message}\nПроверь написание юзернейма.")
                return
            await safe_delete(msg)

    oid = uuid.uuid4().hex[:12]
    orders[oid] = {
        "id": oid,
        "user_id": message.from_user.id,
        "login": login,
        "name": data["name"],
        "price": data["price"],
        "game": game,
        "stars": data.get("stars"),
        "months": data.get("months"),
        "mystars_id": None,
        "status": "new",
    }
    save_orders()
    await state.clear()

    buttons = []
    if XROCKET_API_KEY:
        buttons.append([InlineKeyboardButton(text="🪙 Оплатить криптокошельком", callback_data=f"pay_xr_{oid}")])
    elif CRYPTOBOT_API_TOKEN:
        buttons.append([InlineKeyboardButton(text="🪙 Оплатить криптой", callback_data=f"pay_crypto_{oid}")])
    buttons.append([InlineKeyboardButton(text="💳 Перевод на карту (Вручную)", callback_data=f"pay_card_{oid}")])
    buttons.append([InlineKeyboardButton(text="🏦 СБП (Вручную)", callback_data=f"pay_sbp_{oid}")])

    warn = ""
    if data.get("game") == "brawl":
        warn = ("❗️ <b>ВАЖНО ПЕРЕД ОПЛАТОЙ</b> ❗️\n"
                "Аккаунт <b>обязательно</b> должен быть привязан к <b>Supercell ID</b>.\n"
                "Если привязки нет — гемы не дойдут, а деньги вернуть не получится.\n"
                "Проверь в игре: настройки → Supercell ID.\n\n")

    await message.answer(
        f"Отлично! Твой ID: <b>{esc(login)}</b>\nСумма к оплате: <b>{data['price']}₽</b>.\n\n"
        f"{warn}"
        f"Выбери способ оплаты:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("pay_xr_"))
async def pay_xrocket(callback: types.CallbackQuery):
    await callback.answer()
    order = await get_user_order(callback, callback.data.removeprefix("pay_xr_"))
    if not order:
        return
    await callback.message.answer("⏳ Создаю счёт...")
    invoice = await create_xrocket_invoice(order)
    if not invoice:
        await callback.message.answer(
            "❌ Не получилось создать счёт.\n"
            "Попробуй ещё раз через минуту или выбери карту / СБП."
        )
        return
    order["xr_invoice_id"] = str(invoice["id"])
    order["method"] = "xrocket"
    order["xr_amount"] = invoice.get("amount")
    save_orders()
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💸 Перейти к оплате", url=invoice["link"])],
        [InlineKeyboardButton(text="🔄 Я оплатил, проверить", callback_data=f"xrcheck_{order['id']}")],
    ])
    await callback.message.answer(
        f"К оплате: <b>{order['price']}₽</b>\n"
        f"Сумма в счёте: <b>{invoice.get('amount')} {XROCKET_CURRENCY}</b>\n\n"
        "Нажми кнопку и оплати. Если на кошельке пусто — пополни его там же "
        "картой или через СБП, прямо внутри.\n\n"
        "Как оплатишь — вернись и нажми «Я оплатил, проверить».",
        reply_markup=keyboard,
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("xrcheck_"))
async def xrocket_check(callback: types.CallbackQuery):
    oid = callback.data.removeprefix("xrcheck_")
    order = await get_user_order(callback, oid)
    if not order:
        return
    if order["status"] != "new":
        await callback.answer("Заказ уже оплачен", show_alert=True)
        return
    if not order.get("xr_invoice_id"):
        await callback.answer("Счёт не найден", show_alert=True)
        return
    await callback.answer("Проверяю...")
    status = await xrocket_invoice_status(order["xr_invoice_id"])
    if status == "paid":
        await mark_paid(oid, "криптокошельком")
        await safe_delete(callback.message)
        return
    names = {
        "active": "Счёт ждёт оплаты",
        "partially_paid": "Пришла часть суммы — доплати остаток",
        "expired": "Время счёта истекло",
        "cancelled": "Счёт отменён",
    }
    await callback.answer(names.get(status, f"Статус: {status}"), show_alert=True)


@dp.callback_query(F.data.startswith("pay_crypto_"))
async def pay_crypto(callback: types.CallbackQuery):
    await callback.answer()
    order = await get_user_order(callback, callback.data.removeprefix("pay_crypto_"))
    if not order:
        return
    await callback.message.answer("⏳ Создаю счет...")
    invoice = await create_crypto_invoice(order)
    if not invoice:
        await callback.message.answer("❌ Ошибка при создании счета. Попробуй позже или выбери ручную оплату.")
        return
    order["invoice_id"] = str(invoice["invoice_id"])
    order["method"] = "crypto"
    save_orders()
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💸 Оплатить криптой", url=invoice["bot_invoice_url"])]])
    await callback.message.answer(
        f"Сумма к оплате: <b>{order['price']}₽</b>\n\nНажми кнопку ниже. После оплаты заказ встанет в очередь автоматически — я пришлю подтверждение сюда.",
        reply_markup=keyboard,
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith(("pay_card_", "pay_sbp_")))
async def pay_manual(callback: types.CallbackQuery):
    await callback.answer()
    _, kind, oid = callback.data.split("_")
    order = await get_user_order(callback, oid)
    if not order:
        return
    await safe_delete(callback.message)
    check_keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔄 Проверить оплату", callback_data=f"check_{oid}")]])
    if kind == "card":
        text = (
            f"💳 <b>Перевод на карту</b>\n\n"
            f"Сумма: <b>{order['price']}₽</b>\n"
            f"Банк: <b>{BANK_NAME}</b>\n"
            f"Карта: <code>{CARD_NUMBER}</code>\n\n"
            "Переведи точную сумму и нажми кнопку ниже:"
        )
    else:
        text = (
            f"🏦 <b>Оплата через СБП</b>\n\n"
            f"Сумма: <b>{order['price']}₽</b>\n"
            f"Банк: <b>{BANK_NAME}</b>\n"
            f"Телефон: <code>{SBP_PHONE}</code>\n\n"
            "Переведи точную сумму и нажми кнопку ниже:"
        )
    await callback.message.answer(text, reply_markup=check_keyboard, parse_mode="HTML")


@dp.callback_query(F.data.startswith("check_"))
async def check_payment(callback: types.CallbackQuery):
    await callback.answer()
    oid = callback.data.removeprefix("check_")
    order = await get_user_order(callback, oid)
    if not order:
        return
    await safe_delete(callback.message)
    await callback.message.answer(f"⏳ Запрос отправлен. Проверю платёж и подтвержу — обычно до 15 минут в рабочее время ({WORK_HOURS}).")
    admin_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Подтвердить оплату", callback_data=f"admin_confirm_{oid}")],
        [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"admin_reject_{oid}")],
    ])
    await bot.send_message(
        ADMIN_ID,
        f"💰 <b>ЗАПРОС НА ОПЛАТУ (ВРУЧНУЮ)!</b>\n\nКлиент: {callback.from_user.first_name}\nТовар: {order['name']}\nЛогин/ID: {order['login']}\nСумма: {order['price']}₽\n\nПроверь банк:",
        reply_markup=admin_keyboard,
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("admin_confirm_"))
async def admin_confirm(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer()
    await mark_paid(callback.data.removeprefix("admin_confirm_"), "вручную")
    await safe_delete(callback.message)


@dp.callback_query(F.data.startswith("admin_reject_"))
async def admin_reject(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer()
    oid = callback.data.removeprefix("admin_reject_")
    order = orders.get(oid)
    if order and order["status"] == "new":
        order["status"] = "rejected"
        save_orders()
        await bot.send_message(order["user_id"], f"❌ <b>Оплата не найдена.</b>\nНапиши в поддержку @{SUPPORT_USERNAME}.", parse_mode="HTML")
    await safe_delete(callback.message)


async def mystars_create(oid: str, order: dict):
    """Создаёт заказ в MyStars. Возвращает (ответ_или_None, текст_ошибки_или_None)."""
    if not client:
        return None, "MYSTARS_API_KEY не задан"
    if needs_manual_premium(order):
        return None, "MyStars выдаёт Premium только на 3, 6 или 12 месяцев"
    common = dict(
        recipient=order["login"],
        payment_currency=MYSTARS_PAY_CURRENCY,
        callback_url=f"{WEBHOOK_HOST}/mystars_webhook",
        idempotency_key=f"local-{oid}",
    )
    try:
        if order["game"] == "stars":
            res = await asyncio.to_thread(client.create_order, type="stars", quantity=order["stars"], **common)
        else:
            res = await asyncio.to_thread(client.create_order, type="premium", months=order["months"], **common)
        return res, None
    except Exception as e:
        print(f"MYSTARS ORDER ERROR {oid}: {type(e).__name__}: {e}", flush=True)
        return None, f"{type(e).__name__}: {e}"


@dp.callback_query(F.data.startswith("admin_fulfil_"))
async def admin_fulfil(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer()
    oid = callback.data.removeprefix("admin_fulfil_")
    order = orders.get(oid)
    if not order or order["status"] != "paid":
        await callback.message.answer("Заказ не найден или уже в работе.")
        return

    if needs_manual_premium(order):
        order["status"] = "fulfilling"
        save_orders()
        await callback.message.answer(
            f"💎 <b>Premium на 1 месяц — вручную</b>\n\n"
            f"Заказ: <code>{oid}</code>\n"
            f"Получатель: <b>@{order['login']}</b>\n"
            f"Клиент заплатил: {order['price']}₽\n\n"
            "MyStars выдаёт Premium только на 3, 6 и 12 месяцев, "
            "поэтому месяц оформляем сами — через Fragment или другого поставщика.\n\n"
            "Когда подписка активирована — нажми кнопку ниже.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Выдано, сообщить клиенту", callback_data=f"admin_done_{oid}")
            ]]),
        )
        return

    if order["game"] in ("stars", "tgprem"):
        res, err = await mystars_create(oid, order)
        if err:
            await callback.message.answer(f"❌ MyStars не создал заказ {oid}: {err}")
            return
        order["status"] = "fulfilling"
        order["mystars_id"] = str(res.order_id)
        save_orders()
        pay = res.payment
        if pay:
            fee_note = ""
            fee = getattr(pay, "fee", None)
            if fee and getattr(fee, "processing_fee", None):
                fee_note = f"Комиссия сети (уже в сумме): {fee.processing_fee} {fee.currency}\n"
            deadline = ""
            if getattr(res, "expires_at", None):
                deadline = f"⏳ Оплатить до: <b>{pretty_time(res.expires_at)}</b>\n"
            await callback.message.answer(
                f"🧾 <b>MyStars заказ {oid}</b>\n"
                f"Получатель: <b>{order['login']}</b>\n\n"
                f"Оплати в MyStars: <b>{pay.amount} {pay.amount_units.upper()}</b> "
                f"({currency_label(pay.currency)})\n"
                f"Адрес: <code>{pay.pay_to_address}</code>\n"
                f"Комментарий (memo): <code>{pay.memo}</code>\n"
                f"{fee_note}{deadline}\n"
                "❗️ Комментарий обязателен — без него платёж вернётся отправителю.\n\n"
                "Дальше всё автоматически: статус придёт вебхуком, клиент получит уведомление сам.",
                parse_mode="HTML",
            )
        else:
            await callback.message.answer(
                f"MyStars заказ {res.order_id} создан (статус: {res.status}). Ждём вебхук."
            )
        return

    await callback.message.answer(
        f"Проверь выдачу заказа {oid} ({order['name']}, {order['login']}). Когда выдача готова, нажми:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=(
            [[InlineKeyboardButton(text="📨 Отправить код клиенту", callback_data=f"admin_code_{oid}")]]
            if order.get("game") in ("roblox", "fortnite") else []
        ) + [[InlineKeyboardButton(text="✅ Выдано, сообщить клиенту", callback_data=f"admin_done_{oid}")]]),
    )


@dp.callback_query(F.data.startswith("admin_code_"))
async def admin_code_start(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer()
    oid = callback.data.removeprefix("admin_code_")
    order = orders.get(oid)
    if not order:
        await callback.message.answer("Заказ не найден.")
        return
    await state.update_data(code_oid=oid)
    await state.set_state(AdminStates.waiting_code)
    await callback.message.answer(
        f"Пришли код для заказа {oid} ({order['name']}).\n"
        "Отправь его одним сообщением — бот сразу перешлёт клиенту."
    )


@dp.message(AdminStates.waiting_code)
async def admin_code_send(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    data = await state.get_data()
    oid = data.get("code_oid")
    code = (message.text or "").strip()
    if not code:
        await message.answer("Пришли код текстом.")
        return
    order = orders.get(oid)
    if not order:
        await message.answer("Заказ не найден.")
        await state.clear()
        return
    order["status"] = "fulfilled"
    order["code"] = code
    save_orders()

    how = ("1. Открой <b>roblox.com/redeem</b> и войди в аккаунт\n"
           "2. Введи код из сообщения\n"
           "3. Нажми «Redeem» — баланс зачислится сразу"
           if order.get("game") == "roblox" else
           "1. Открой <b>epicgames.com/redeem</b>\n"
           "2. Войди в аккаунт Epic Games\n"
           "3. Введи код и подтверди")

    await bot.send_message(
        order["user_id"],
        f"🎁 <b>Твой код готов!</b>\n\n"
        f"Заказ: {order['name']}\n\n"
        f"Код: <code>{code}</code>\n\n"
        f"Как активировать:\n{how}\n\n"
        "⚠️ Код одноразовый, никому его не пересылай.\n"
        "Если что-то не получилось — напиши в поддержку, поможем.",
        parse_mode="HTML",
    )
    await message.answer(f"✅ Код отправлен клиенту по заказу {oid}.")
    await state.clear()


@dp.callback_query(F.data.startswith("admin_done_"))
async def admin_done(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer()
    oid = callback.data.removeprefix("admin_done_")
    order = orders.get(oid)
    if not order or order["status"] not in ("paid", "fulfilling"):
        await callback.message.answer("Заказ не найден или уже выполнен.")
        return
    order["status"] = "fulfilled"
    save_orders()
    await bot.send_message(order["user_id"], "🏁 <b>Заказ успешно выполнен!</b>\n\nСпасибо, что выбрали нас!", parse_mode="HTML")
    await safe_delete(callback.message)


async def handle_mystars_webhook(request):
    """Вебхук MyStars: проверяем подпись и двигаем заказ сами."""
    raw = await request.read()
    if not MYSTARS_WEBHOOK_SECRET or not verify_webhook_signature(
        raw, request.headers.get("X-Faas-Signature"), MYSTARS_WEBHOOK_SECRET
    ):
        print("MYSTARS WEBHOOK: плохая подпись", flush=True)
        return web.Response(status=403, text="bad signature")

    try:
        ev = json.loads(raw)
        mid = str(ev.get("order_id", ""))
        status = str(ev.get("status", ""))
        oid = next((k for k, o in orders.items() if o.get("mystars_id") == mid), None)
        if not oid:
            return web.Response(text="OK")
        order = orders[oid]
        print(f"MYSTARS WEBHOOK {oid}: {status}", flush=True)

        if status == "delivered" and order["status"] != "fulfilled":
            order["status"] = "fulfilled"
            order["mystars_status"] = status
            save_orders()
            await bot.send_message(
                order["user_id"],
                f"🏁 <b>Заказ {oid} выполнен!</b>\n\n"
                f"{order['name']} зачислен на <b>{order['login']}</b>\n\n"
                "Спасибо, что выбрали нас!",
                parse_mode="HTML",
            )
            await bot.send_message(ADMIN_ID, f"✅ Заказ {oid} выдан автоматически (MyStars)")

        elif status in ("failed", "reversed", "expired") and order["status"] != "failed":
            reason = ev.get("failure_reason") or "не указана"
            order["status"] = "failed"
            order["mystars_status"] = status
            save_orders()
            await bot.send_message(
                ADMIN_ID,
                f"⚠️ Заказ {oid} не выполнен в MyStars: {status}\nПричина: {reason}",
            )
            await bot.send_message(
                order["user_id"],
                f"❌ <b>Заказ {oid} не выполнен</b>\n\nНапиши в поддержку @{SUPPORT_USERNAME}, разберёмся и вернём деньги, если нужно.",
                parse_mode="HTML",
            )
        else:
            order["mystars_status"] = status
            save_orders()
    except Exception as e:
        print(f"MYSTARS WEBHOOK ERROR: {type(e).__name__}: {e}", flush=True)
    return web.Response(text="OK")


async def crypto_setup_webhook() -> None:
    """У CryptoBot в API нет метода setWebhook — адрес задаётся в самом боте @CryptoBot.

    Поэтому здесь только проверяем, что токен живой, и печатаем адрес, который надо вписать.
    Если адрес не задан — оплата всё равно засчитывается: crypto_poller проверяет счета раз в минуту.
    """
    if not CRYPTOBOT_API_TOKEN:
        print("CRYPTO SETUP: токен не задан — оплата только через проверку раз в минуту", flush=True)
        return
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(
                f"{CRYPTO_API}/getMe",
                headers={"Crypto-Pay-API-Token": CRYPTOBOT_API_TOKEN},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as r:
                data = await r.json()
        if data.get("ok"):
            app_name = (data.get("result") or {}).get("name", "приложение")
            print(f"CRYPTO SETUP: токен рабочий ({app_name})", flush=True)
            print(f"CRYPTO SETUP: Webhook URL для @CryptoBot → {WEBHOOK_HOST}/crypto_webhook", flush=True)
            print("CRYPTO SETUP: пока адрес не вписан, оплата засчитывается проверкой раз в минуту", flush=True)
        else:
            print(f"CRYPTO SETUP: токен не принят — {data}", flush=True)
    except Exception as e:
        print(f"CRYPTO SETUP ERROR: {type(e).__name__}: {e}", flush=True)


async def xrocket_poller():
    """Страховка: раз в минуту проверяет неоплаченные счета xRocket.
    Если вебхук дошёл — заказ уже оплачен, и проверка ничего не делает."""
    await asyncio.sleep(25)
    while True:
        try:
            pending = [o for o in orders.values()
                       if o.get("xr_invoice_id") and o.get("status") == "new"
                       and o.get("method") == "xrocket"]
            if pending and XROCKET_API_KEY:
                for o in pending[:10]:
                    status = await xrocket_invoice_status(o["xr_invoice_id"])
                    if status == "paid":
                        await mark_paid(o["id"], "криптокошельком (проверка)")
        except Exception as e:
            print(f"XR POLLER ERROR: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(60)


async def crypto_poller():
    """Страховка: раз в минуту проверяет неоплаченные счета CryptoBot.
    Если вебхук дошёл — заказ уже оплачен, и проверка ничего не делает."""
    await asyncio.sleep(20)
    while True:
        try:
            pending = [o for o in orders.values()
                       if o.get("invoice_id") and o.get("status") == "new" and o.get("method") == "crypto"]
            if pending and CRYPTOBOT_API_TOKEN:
                ids = ",".join(str(o["invoice_id"]) for o in pending)
                async with aiohttp.ClientSession() as s:
                    async with s.get(
                        f"{CRYPTO_API}/getInvoices",
                        params={"invoice_ids": ids},
                        headers={"Crypto-Pay-API-Token": CRYPTOBOT_API_TOKEN},
                        timeout=aiohttp.ClientTimeout(total=20),
                    ) as r:
                        data = await r.json()
                res = data.get("result") or {}
                items = res.get("items", []) if isinstance(res, dict) else res
                for inv in items:
                    if inv.get("status") == "paid":
                        await mark_paid(str(inv.get("payload", "")), "криптой (проверка)")
        except Exception as e:
            print(f"CRYPTO POLLER ERROR: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(60)


async def handle_xrocket_webhook(request):
    """События xRocket Pay: подпись проверяется по заголовкам Signature / Signature-Timestamp."""
    raw = await request.read()
    sig = request.headers.get("Signature")
    ts = request.headers.get("Signature-Timestamp")
    if not xrocket_signature_ok(raw, sig, ts):
        print(f"XR WEBHOOK: подпись не сошлась (sig={bool(sig)}, ts={bool(ts)})", flush=True)
        return web.Response(status=401, text="bad signature")
    try:
        data = json.loads(raw)
        invoice = data.get("data") or {}
        if invoice.get("status") == "paid":
            oid = str(invoice.get("payload") or "")
            if oid:
                await mark_paid(oid, "криптокошельком")
    except Exception as e:
        print(f"XR WEBHOOK ERROR: {type(e).__name__}: {e}", flush=True)
    return web.Response(text="OK")


async def handle_ping(request):
    return web.Response(text="OK")


async def handle_faq_page(request):
    """Страница FAQ для кнопки внутри Telegram."""
    return web.Response(
        text=render_faq_page(),
        content_type="text/html",
        charset="utf-8",
        headers={"Cache-Control": "no-cache"},
    )


async def handle_crypto_webhook(request):
    raw = await request.read()
    if not crypto_signature_ok(raw, request.headers.get("crypto-pay-api-signature")):
        return web.Response(status=403, text="bad signature")
    try:
        data = json.loads(raw)
        if data.get("update_type") == "invoice_paid":
            await mark_paid(data["payload"]["payload"], "криптой")
    except Exception as e:
        print(f"CRYPTO WEBHOOK ERROR: {type(e).__name__}: {e}", flush=True)
    return web.Response(text="OK")


async def on_startup(app: web.Application):
    await bot.delete_webhook(drop_pending_updates=False)
    await bot.set_webhook(WEBHOOK_URL)
    await orders_startup_sync()
    app["orders_sync"] = asyncio.create_task(orders_sync_loop())
    await crypto_setup_webhook()
    app["crypto_poller"] = asyncio.create_task(crypto_poller())
    app["xrocket_poller"] = asyncio.create_task(xrocket_poller())
    if XROCKET_API_KEY:
        print(f"XR SETUP: ключ задан, счета в {XROCKET_CURRENCY}", flush=True)
        print(f"XR SETUP: Webhook URL → {WEBHOOK_HOST}/xrocket_webhook", flush=True)
        if not XROCKET_WEBHOOK_SECRET:
            print("XR SETUP: секрет вебхука не задан — оплата пойдёт через проверку раз в минуту", flush=True)
    else:
        print("XR SETUP: ключ не задан — кнопка xRocket скрыта", flush=True)
    await apply_profile_status(force=True)
    app["profile_watcher"] = asyncio.create_task(profile_watcher())


def main():
    app = web.Application()
    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)
    app.router.add_get("/ping", handle_ping)
    app.router.add_get("/faq", handle_faq_page)
    app.router.add_post("/crypto_webhook", handle_crypto_webhook)
    app.router.add_post("/xrocket_webhook", handle_xrocket_webhook)
    app.router.add_post("/mystars_webhook", handle_mystars_webhook)
    app.on_startup.append(on_startup)
    web.run_app(app, host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))


if __name__ == "__main__":
    main()
