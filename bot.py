"""Siris — Telegram-помощник, работает на Claude."""
import base64, html, logging, os, re, uuid
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading

import anthropic
from telegram import Update, BotCommand
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # не писать токен в логи

TOKEN = os.environ["BOT_TOKEN"]
MODEL = os.environ.get("MODEL", "claude-haiku-5-5")
OWNER_IDS = {int(x) for x in re.findall(r"\d+", os.environ.get("OWNER_IDS", ""))}
HISTORY = int(os.environ.get("HISTORY", "20"))          # сколько последних сообщений помнить
MAX_TOKENS = int(os.environ.get("MAX_TOKENS", "2048"))

SYSTEM = (
    "Ты — Siris, дружелюбный и толковый помощник в Telegram. Работаешь на модели Claude от Anthropic. "
    "Отвечай на языке собеседника, по делу и без лишней воды. Сообщения читают с телефона, "
    "поэтому пиши коротко: несколько абзацев или короткий список. Можно использовать **жирный**, "
    "`код` и блоки ``` для кода. Таблицы не используй — Telegram их не показывает."
)

client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY") or "not-set")
memory: dict[int, deque] = defaultdict(lambda: deque(maxlen=HISTORY))


def allowed(update: Update) -> bool:
    return update.effective_user is not None and update.effective_user.id in OWNER_IDS


def to_html(text: str) -> str:
    """Переводит простой markdown Claude в HTML, который понимает Telegram."""
    parts = re.split(r"(```[\s\S]*?```)", text)
    out = []
    for p in parts:
        if p.startswith("```") and p.endswith("```"):
            code = re.sub(r"^```[^\n]*\n?", "", p)[:-3]
            out.append(f"<pre>{html.escape(code)}</pre>")
            continue
        p = html.escape(p)
        p = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", p)
        p = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", p)
        p = re.sub(r"(?m)^#{1,6}\s*(.+)$", r"<b>\1</b>", p)
        p = re.sub(r"(?m)^(\s*)[-*]\s+", r"\1• ", p)
        out.append(p)
    return "".join(out)


def chunks(text: str, size: int = 3800):
    while text:
        if len(text) <= size:
            yield text
            return
        cut = text.rfind("\n", 0, size)
        cut = cut if cut > size // 2 else size
        yield text[:cut]
        text = text[cut:].lstrip("\n")


async def send(update: Update, text: str):
    for part in chunks(text):
        try:
            await update.message.reply_html(to_html(part), disable_web_page_preview=True)
        except Exception:
            await update.message.reply_text(part, disable_web_page_preview=True)


async def ask_claude(chat_id: int, content) -> str:
    history = memory[chat_id]
    history.append({"role": "user", "content": content})
    msgs = list(history)
    while msgs and msgs[0]["role"] != "user":   # история должна начинаться с вопроса
        msgs.pop(0)
    resp = await __import__("asyncio").to_thread(
        client.messages.create, model=MODEL, max_tokens=MAX_TOKENS, system=SYSTEM, messages=msgs)
    answer = "".join(b.text for b in resp.content if b.type == "text").strip() or "…"
    # картинки в памяти не храним — они дорогие; оставляем только подпись
    if isinstance(content, list):
        history[-1] = {"role": "user", "content": "[фото] " + next(
            (c["text"] for c in content if c.get("type") == "text"), "")}
    history.append({"role": "assistant", "content": answer})
    return answer


async def start(update: Update, _):
    uid = update.effective_user.id
    if not allowed(update):
        await update.message.reply_text(
            f"Привет! Я Siris — помощник на Claude.\n\nЭтот бот личный. Ваш Telegram ID: {uid}\n"
            "Если вы владелец — добавьте этот номер в переменную OWNER_IDS на сервере.")
        return
    await update.message.reply_text(
        "Привет! Я Siris 👋 Работаю на Claude.\n\nСпрашивай что угодно, присылай фото или скриншоты.\n"
        "/new — начать новый разговор")


async def new_chat(update: Update, _):
    if not allowed(update):
        return
    memory.pop(update.effective_chat.id, None)
    await update.message.reply_text("🧹 Начинаем новый разговор.")


async def on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.message.reply_text(
            f"Этот бот личный. Ваш Telegram ID: {update.effective_user.id}")
        return
    msg = update.message
    await ctx.bot.send_chat_action(msg.chat_id, ChatAction.TYPING)
    try:
        if msg.photo:
            f = await msg.photo[-1].get_file()
            data = bytes(await f.download_as_bytearray())
            content = [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": base64.b64encode(data).decode()}},
                {"type": "text", "text": msg.caption or "Что на этом изображении?"},
            ]
        else:
            content = msg.text
        answer = await ask_claude(msg.chat_id, content)
        await send(update, answer)
    except anthropic.AuthenticationError:
        await msg.reply_text("⚠️ Неверный ключ Claude API. Проверьте ANTHROPIC_API_KEY на сервере.")
    except anthropic.RateLimitError:
        await msg.reply_text("⏳ Слишком много запросов. Подождите минуту и попробуйте снова.")
    except anthropic.BadRequestError as e:
        logging.warning("bad request: %s", e)
        if "credit" in str(e).lower() or "balance" in str(e).lower():
            await msg.reply_text("💳 На балансе Claude API закончились деньги. Пополните его на console.anthropic.com.")
        else:
            memory.pop(msg.chat_id, None)
            await msg.reply_text("😔 Не получилось ответить. Я очистил разговор — попробуйте ещё раз.")
    except Exception as e:
        logging.exception("error: %s", e)
        memory[msg.chat_id] and memory[msg.chat_id].pop()
        await msg.reply_text("😔 Что-то пошло не так. Попробуйте ещё раз.")


async def post_init(app: Application):
    await app.bot.set_my_commands([BotCommand("new", "Новый разговор"), BotCommand("start", "О боте")])


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"Siris ok")
    def log_message(self, *a): pass


app = Application.builder().token(TOKEN).concurrent_updates(True).post_init(post_init).build()
app.add_handler(CommandHandler("start", start))
app.add_handler(CommandHandler("new", new_chat))
app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.PHOTO, on_message))

PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("PUBLIC_URL")
PORT = int(os.environ.get("PORT", "10000"))
if PUBLIC_URL:
    path = "tg-" + TOKEN.split(":")[0]
    app.run_webhook(listen="0.0.0.0", port=PORT, url_path=path,
                    webhook_url=f"{PUBLIC_URL.rstrip('/')}/{path}",
                    secret_token=uuid.uuid5(uuid.NAMESPACE_URL, TOKEN).hex)
else:
    threading.Thread(target=lambda: HTTPServer(("0.0.0.0", PORT), Health).serve_forever(), daemon=True).start()
    app.run_polling(drop_pending_updates=True)
