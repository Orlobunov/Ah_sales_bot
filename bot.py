import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, date, time, timedelta
import threading
import time as time_module

from dotenv import load_dotenv
import telebot  # pyTelegramBotAPI
import schedule

# Загружаем токен из .env
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не найден в .env")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

DB_PATH = "orders.db"

# 🔴 chat_id чата с продажами (куда слать авто-отчёты)
TARGET_CHAT_ID = -1002068994192


@dataclass
class OrderItem:
    title: str
    qty: int
    price: float
    line_total: float


@dataclass
class ParsedOrder:
    order_id: str
    total_amount: float
    shipping: float | None
    items: list[OrderItem]


# ----- БАЗА ДАННЫХ -----


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT UNIQUE,
            chat_id INTEGER,
            message_id INTEGER,
            created_at TEXT,
            total_amount REAL,
            shipping REAL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT,
            title TEXT,
            qty INTEGER,
            price REAL,
            line_total REAL
        )
        """
    )

    conn.commit()
    conn.close()


def save_order(
    chat_id: int,
    message_id: int,
    parsed: ParsedOrder,
    created_at: str | None = None,
):
    """
    created_at:
      - None  -> текущее время (для живых сообщений из чата)
      - строка ISO -> используем её (для импорта истории)
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    if created_at is None:
        created_at = datetime.now().isoformat()

    cur.execute(
        """
        INSERT OR IGNORE INTO orders
        (order_id, chat_id, message_id, created_at, total_amount, shipping)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            parsed.order_id,
            chat_id,
            message_id,
            created_at,
            parsed.total_amount,
            parsed.shipping,
        ),
    )

    # если заказ новый, добавляем позиции
    cur.execute("SELECT changes()")
    if cur.fetchone()[0]:
        for item in parsed.items:
            cur.execute(
                """
                INSERT INTO items (order_id, title, qty, price, line_total)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    parsed.order_id,
                    item.title,
                    item.qty,
                    item.price,
                    item.line_total,
                ),
            )

    conn.commit()
    conn.close()


# ----- ПАРСИНГ СООБЩЕНИЙ С ЗАКАЗАМИ -----


def _parse_number(s: str) -> float:
    return float(s.replace(" ", "").replace(",", "."))


def parse_order_message(text: str) -> ParsedOrder | None:
    # Быстрый фильтр: должно быть "Order #" и "Payment Amount"
    if "Order #" not in text or "Payment Amount" not in text:
        return None

    order_match = re.search(r"Order\s+#(\d+)", text)
    if not order_match:
        return None
    order_id = order_match.group(1)

    total_match = re.search(r"Payment Amount:\s*([\d\s.,]+)", text)
    if not total_match:
        return None
    total_amount = _parse_number(total_match.group(1))

    shipping_match = re.search(r"СДЭК[^:]*:\s*([\d\s.,]+)", text)
    shipping = _parse_number(shipping_match.group(1)) if shipping_match else None

    items: list[OrderItem] = []
    for line in text.splitlines():
        # пример строки:
        # 1. ВАСИЛИСА: 6490 (1 x 6490) gzh5
        m = re.match(
            r"\s*\d+\.\s*(.+?):\s*([\d\s.,]+)\s*\(\s*(\d+)\s*x\s*([\d\s.,]+)\s*\)",
            line,
        )
        if m:
            title = m.group(1).strip()
            line_total = _parse_number(m.group(2))
            qty = int(m.group(3))
            price = _parse_number(m.group(4))
            items.append(OrderItem(title, qty, price, line_total))

    return ParsedOrder(order_id, total_amount, shipping, items)


# ----- СВОДКИ ЗА ПЕРИОД -----


def _fmt_money(x: float) -> str:
    return f"{x:,.0f} ₽".replace(",", " ")


def get_summary_for_period(start_dt: datetime, end_dt: datetime) -> str | None:
    """
    start_dt включительно, end_dt НЕ включительно.
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    cur.execute(
        """
        SELECT order_id, total_amount, COALESCE(shipping, 0)
        FROM orders
        WHERE datetime(created_at) >= ?
          AND datetime(created_at) < ?
        """,
        (start_dt.isoformat(), end_dt.isoformat()),
    )
    orders = cur.fetchall()
    if not orders:
        conn.close()
        return None

    total_orders = len(orders)
    total_amount = sum(o[1] for o in orders)
    total_shipping = sum(o[2] for o in orders)
    avg_check = total_amount / total_orders if total_orders else 0.0

    cur.execute(
        """
        SELECT title, SUM(qty) as total_qty, SUM(line_total) as total_sum
        FROM items
        WHERE order_id IN (
            SELECT order_id FROM orders
            WHERE datetime(created_at) >= ?
              AND datetime(created_at) < ?
        )
        GROUP BY title
        ORDER BY total_qty DESC
        """,
        (start_dt.isoformat(), end_dt.isoformat()),
    )
    items = cur.fetchall()
    conn.close()

    lines: list[str] = []

    # Заголовок по датам
    end_date = (end_dt - timedelta(seconds=1)).date()
    if start_dt.date() == end_date:
        lines.append(f"Итоги за {start_dt.date().strftime('%d.%m.%Y')}:")
    else:
        lines.append(
            "Итоги за период "
            f"{start_dt.date().strftime('%d.%m.%Y')} – "
            f"{end_date.strftime('%d.%m.%Y')}:"
        )

    lines.append(f"— Заказов: {total_orders}")
    lines.append(f"— Общая выручка: {_fmt_money(total_amount)}")
    lines.append(f"— Доставка всего: {_fmt_money(total_shipping)}")
    lines.append(f"— Средний чек: {_fmt_money(avg_check)}")
    lines.append("")
    lines.append("По позициям:")

    for title, qty, sum_ in items:
        lines.append(f"• {title} — {qty} шт / {_fmt_money(sum_)}")

    return "\n".join(lines)


def get_today_bounds() -> tuple[datetime, datetime]:
    today = date.today()
    start = datetime.combine(today, time(0, 0))
    end = start + timedelta(days=1)
    return start, end


# ----- КОМАНДЫ БОТА -----


@bot.message_handler(commands=["start"])
def cmd_start(message: telebot.types.Message):
    bot.reply_to(
        message,
        "Привет! Я бот-отчёт по продажам.\n"
        "Я собираю заказы из этого чата.\n\n"
        "Команды:\n"
        "/summary — сегодня\n"
        "/summaryweek — последние 7 дней\n"
        "/summarymonth — текущий месяц\n"
        "/summaryyear — текущий год",
    )


@bot.message_handler(commands=["chatid"])
def cmd_chatid(message: telebot.types.Message):
    bot.reply_to(message, f"chat_id этого чата: <code>{message.chat.id}</code>")


@bot.message_handler(commands=["summary"])
def cmd_summary_today(message: telebot.types.Message):
    start, end = get_today_bounds()
    text = get_summary_for_period(start, end)
    if text:
        bot.reply_to(message, text)
    else:
        bot.reply_to(message, "За сегодня заказов пока нет.")


@bot.message_handler(commands=["summaryweek", "summary_week"])
def cmd_summary_week(message: telebot.types.Message):
    today = date.today()
    start_date = today - timedelta(days=6)  # последние 7 дней включая сегодня
    start = datetime.combine(start_date, time(0, 0))
    end = datetime.combine(today + timedelta(days=1), time(0, 0))
    text = get_summary_for_period(start, end)
    if text:
        bot.reply_to(message, text)
    else:
        bot.reply_to(message, "За последние 7 дней заказов нет.")


@bot.message_handler(commands=["summarymonth", "summary_month"])
def cmd_summary_month(message: telebot.types.Message):
    today = date.today()
    start_date = date(today.year, today.month, 1)
    start = datetime.combine(start_date, time(0, 0))
    end = datetime.combine(today + timedelta(days=1), time(0, 0))
    text = get_summary_for_period(start, end)
    if text:
        bot.reply_to(message, text)
    else:
        bot.reply_to(message, "За текущий месяц заказов нет.")


@bot.message_handler(commands=["summaryyear", "summary_year"])
def cmd_summary_year(message: telebot.types.Message):
    today = date.today()
    start_date = date(today.year, 1, 1)
    start = datetime.combine(start_date, time(0, 0))
    end = datetime.combine(today + timedelta(days=1), time(0, 0))
    text = get_summary_for_period(start, end)
    if text:
        bot.reply_to(message, text)
    else:
        bot.reply_to(message, "За текущий год заказов нет.")


# ----- ЛОВИМ НОВЫЕ ЗАКАЗЫ ИЗ ЧАТА -----


@bot.message_handler(func=lambda m: m.text is not None)
def catch_order(message: telebot.types.Message):
    parsed = parse_order_message(message.text)
    if not parsed:
        return
    save_order(
        chat_id=message.chat.id,
        message_id=message.message_id,
        parsed=parsed,
    )


# ----- АВТО-ОТЧЁТ КАЖДОЕ УТРО В 10:00 (по локальному времени, за вчера) -----


def send_yesterday_summary():
    if TARGET_CHAT_ID is None:
        return

    yesterday = date.today() - timedelta(days=1)
    start = datetime.combine(yesterday, time(0, 0))
    end = start + timedelta(days=1)

    text = get_summary_for_period(start, end)
    if text:
        try:
            bot.send_message(TARGET_CHAT_ID, text)
        except Exception as e:
            print("Ошибка при отправке авто-отчёта:", e)


def scheduler_thread():
    # каждый день в 10:00 (по времени системы — ставь Свердловск в настройках macOS)
    schedule.every().day.at("05:00").do(send_yesterday_summary)
    while True:
        schedule.run_pending()
        time_module.sleep(30)


# ----- ЗАПУСК -----


if __name__ == "__main__":
    init_db()
    # запускаем планировщик в отдельном потоке
    threading.Thread(target=scheduler_thread, daemon=True).start()
    print("Бот запущен. Нажми Ctrl+C в терминале, чтобы остановить.")
    bot.infinity_polling()
