"""Telegram media downloader bot (webhook mode).

Sends a link -> bot offers: best video, audio only, or lower quality.
Files above MAX_UPLOAD_MB are refused with clear alternatives instead of failing.
Access is limited to the admin and the people the admin adds (/allow <id>).
The allow-list is kept in a pinned message in the admin chat, so it survives restarts.
"""
import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid

from aiohttp import ClientSession, ClientTimeout, FormData, web

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "50") or 50)
PUBLIC_URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
PORT = int(os.environ.get("PORT", "8080") or 8080)
API = f"https://api.telegram.org/bot{BOT_TOKEN}"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("dlbot")

URL_RE = re.compile(r"https?://[^\s<>\"']+")

STATE = {
    "allowed": set(),
    "allow_msg_id": None,
    "bot_username": None,
    "webhook_ok": False,
    "webhook_error": None,
    "updates": 0,
    "last_update_at": None,
    "last_from_admin": None,
    "youtube_probe": None,
}

PENDING = {}          # short id -> url
SEM = asyncio.Semaphore(2)
BUSY = set()          # user ids currently downloading

ALLOW_TAG = "DLBOT_ALLOW="


# ---------------------------------------------------------------- Telegram API
async def api(method, payload=None, files=None, timeout=60):
    """Call a Bot API method. Never logs the token."""
    data = FormData()
    for k, v in (payload or {}).items():
        if isinstance(v, (dict, list)):
            v = json.dumps(v)
        data.add_field(k, str(v))
    handles = []
    try:
        for field, path, filename in (files or []):
            fh = open(path, "rb")
            handles.append(fh)
            data.add_field(field, fh, filename=filename)
        async with ClientSession(timeout=ClientTimeout(total=timeout)) as s:
            async with s.post(f"{API}/{method}", data=data) as r:
                return await r.json()
    finally:
        for fh in handles:
            try:
                fh.close()
            except Exception:
                pass


async def send(chat_id, text, keyboard=None, reply_to=None):
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    try:
        return await api("sendMessage", payload)
    except Exception as exc:  # pragma: no cover - network
        log.warning("sendMessage failed: %s", exc)
        return None


# ---------------------------------------------------------------- allow-list
async def load_allow():
    """Read the allow-list from the pinned message in the admin chat."""
    ids = set()
    if ADMIN_ID:
        ids.add(ADMIN_ID)
    env_ids = os.environ.get("ALLOWED_IDS", "")
    for part in re.split(r"[,\s]+", env_ids):
        if part.isdigit():
            ids.add(int(part))
    msg_id = None
    try:
        res = await api("getChat", {"chat_id": ADMIN_ID})
        pinned = (res.get("result") or {}).get("pinned_message") or {}
        text = pinned.get("text") or ""
        if ALLOW_TAG in text:
            msg_id = pinned.get("message_id")
            for part in re.split(r"[,\s]+", text.split(ALLOW_TAG, 1)[1].strip()):
                if part.isdigit():
                    ids.add(int(part))
    except Exception as exc:
        log.warning("load_allow failed: %s", exc)
    STATE["allowed"] = ids
    STATE["allow_msg_id"] = msg_id
    if msg_id is None:
        await save_allow()
    log.info("allow-list loaded: %s users", len(ids))


async def save_allow():
    if not ADMIN_ID:
        return
    text = ALLOW_TAG + ",".join(str(i) for i in sorted(STATE["allowed"]))
    msg_id = STATE["allow_msg_id"]
    try:
        if msg_id:
            res = await api("editMessageText", {"chat_id": ADMIN_ID, "message_id": msg_id, "text": text})
            if not res.get("ok"):
                msg_id = None
        if not msg_id:
            res = await api("sendMessage", {"chat_id": ADMIN_ID, "text": text, "disable_web_page_preview": True})
            msg_id = (res.get("result") or {}).get("message_id")
            if msg_id:
                await api("pinChatMessage", {"chat_id": ADMIN_ID, "message_id": msg_id,
                                             "disable_notification": True})
        STATE["allow_msg_id"] = msg_id
    except Exception as exc:
        log.warning("save_allow failed: %s", exc)


def is_allowed(uid):
    return uid == ADMIN_ID or uid in STATE["allowed"]


# ---------------------------------------------------------------- downloads
def _ydl_opts(kind, outdir, clients=None):
    import yt_dlp  # imported lazily so the web server can boot even if it is slow

    opts = {
        "outtmpl": os.path.join(outdir, "%(title).80B-%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": False,
        "max_filesize": MAX_UPLOAD_MB * 1024 * 1024,
        "retries": 3,
        "socket_timeout": 30,
    }
    if clients:
        opts["extractor_args"] = {"youtube": {"player_client": clients}}
    try:
        import imageio_ffmpeg
        opts["ffmpeg_location"] = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    if kind == "audio":
        opts["format"] = "ba/b"
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                                   "preferredquality": "192"}]
    elif kind == "low":
        opts["format"] = "bv*[height<=480][ext=mp4]+ba[ext=m4a]/b[height<=480]/bv*[height<=480]+ba/b[height<=480]/b"
        opts["merge_output_format"] = "mp4"
    else:
        opts["format"] = "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"
        opts["merge_output_format"] = "mp4"
    return opts


BOT_CHECK = ("sign in to confirm", "not a bot", "confirm you", "bot check", "429", "too many requests")
CLIENT_CHAINS = [[], ["android"], ["ios"], ["tv"], ["web_safari"], ["mweb"]]


def _download(kind, url, outdir):
    """Try the default clients, then a few alternates when YouTube asks for a sign-in."""
    last = None
    for clients in CLIENT_CHAINS:
        try:
            return _download_once(kind, url, outdir, clients or None)
        except Exception as exc:
            last = exc
            msg = str(exc).lower()
            if "youtube" not in msg and "youtu.be" not in url:
                raise
            if not any(tok in msg for tok in BOT_CHECK):
                raise
            log.warning("youtube bot-check with clients=%s, trying next", clients or "default")
            continue
    raise last


def _download_once(kind, url, outdir, clients):
    import yt_dlp
    opts = _ydl_opts(kind, outdir, clients)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if info is None:
            raise RuntimeError("no media found")
        if "entries" in info:
            info = next((e for e in info["entries"] if e), None)
            if not info:
                raise RuntimeError("no media found")
        path = ydl.prepare_filename(info)
        if kind == "audio":
            cand = os.path.splitext(path)[0] + ".mp3"
            if os.path.exists(cand):
                path = cand
        if not os.path.exists(path):
            found = [os.path.join(outdir, f) for f in os.listdir(outdir)]
            found = [f for f in found if os.path.isfile(f)]
            if not found:
                raise RuntimeError("download produced no file (probably larger than the limit)")
            path = max(found, key=os.path.getsize)
        return path, info


def human(nbytes):
    mb = nbytes / (1024 * 1024)
    if mb >= 1:
        return f"{mb:.0f} MB"
    return f"{nbytes / 1024:.0f} KB"


async def handle_download(chat_id, user_id, pending_id, kind, message_id=None):
    url = PENDING.get(pending_id)
    if not url:
        await send(chat_id, "الرابط ده انتهت صلاحيته. ابعت الرابط تاني.")
        return
    if user_id in BUSY:
        await send(chat_id, "لسه فيه تحميل شغال عندك. استنى لما يخلص.")
        return
    BUSY.add(user_id)
    outdir = tempfile.mkdtemp(prefix="dlbot-")
    status = await send(chat_id, "⏳ بحمّل… ممكن ياخد دقيقة.")
    try:
        async with SEM:
            path, info = await asyncio.to_thread(_download, kind, url, outdir)
        size = os.path.getsize(path)
        title = (info.get("title") or "media")[:900]
        if size > MAX_UPLOAD_MB * 1024 * 1024:
            await send(
                chat_id,
                f"الملف حجمه {human(size)}، وأكبر حجم تليجرام بيقبله من البوت {MAX_UPLOAD_MB} MB.\n"
                "تقدر تجيب نسخة أصغر:",
                keyboard=[[
                    {"text": "🎵 صوت بس", "callback_data": f"dl:audio:{pending_id}"},
                    {"text": "📉 جودة أقل (480p)", "callback_data": f"dl:low:{pending_id}"},
                ]],
            )
            return
        if kind == "audio":
            res = await api("sendAudio",
                            {"chat_id": chat_id, "caption": title, "title": title[:60],
                             "performer": (info.get("uploader") or "")[:60]},
                            files=[("audio", path, os.path.basename(path))], timeout=600)
        else:
            res = await api("sendVideo",
                            {"chat_id": chat_id, "caption": title, "supports_streaming": "true"},
                            files=[("video", path, os.path.basename(path))], timeout=600)
        if not res.get("ok"):
            log.warning("telegram refused upload: %s", str(res.get("description"))[:200])
            await send(chat_id, "تليجرام رفض يرفع الملف ده. جرّب جودة أقل أو صوت بس.")
    except Exception as exc:
        reason = str(exc)
        log.warning("download failed for %s: %s", url, reason.split("\n")[0][:300])
        low = reason.lower()
        if any(tok in low for tok in BOT_CHECK) and ("youtube" in low or "youtu.be" in url):
            await send(chat_id,
                       "يوتيوب رافض التحميل من السيرفر (بيطلب تسجيل دخول/تأكيد إنك مش بوت).\n"
                       "ده بيحصل مع سيرفرات مجانية. جرّب لينك من موقع تاني، أو قولي وأنا أدور على حل.")
        elif "larger than max" in low or "filesize" in low:
            await send(chat_id,
                       f"الملف أكبر من {MAX_UPLOAD_MB} MB. جرّب نسخة أصغر:",
                       keyboard=[[
                           {"text": "🎵 صوت بس", "callback_data": f"dl:audio:{pending_id}"},
                           {"text": "📉 جودة أقل (480p)", "callback_data": f"dl:low:{pending_id}"},
                       ]])
        else:
            await send(chat_id,
                       "مش عارف أحمّل الرابط ده دلوقتي. جرّب تاني، أو ابعت لينك تاني.\n"
                       "لو بتتكرر مع نفس الموقع قولي وأنا أشوفه.")
    finally:
        BUSY.discard(user_id)
        shutil.rmtree(outdir, ignore_errors=True)


# ---------------------------------------------------------------- handlers
HELP = (
    "ابعتلي أي لينك (يوتيوب، انستجرام، تيك توك، فيسبوك…) وأنا هنزّلهولك.\n\n"
    "بتختار: 🎬 أفضل جودة فيديو، أو 🎵 صوت بس، أو 📉 جودة أقل.\n"
    f"أقصى حجم للملف {MAX_UPLOAD_MB} MB (حد تليجرام للبوتات). لو الملف أكبر هقولك وهمسك اختيارات أصغر.\n\n"
    "أوامر:\n"
    "/id — رقم حسابك\n"
    "/help — الرسالة دي"
)


async def handle_message(msg):
    chat_id = msg["chat"]["id"]
    uid = (msg.get("from") or {}).get("id")
    text = (msg.get("text") or "").strip()
    if not uid:
        return

    if text.startswith("/start") or text.startswith("/help"):
        if not is_allowed(uid):
            await send(chat_id, f"البوت ده خاص. ابعت رقمك ده للأدمن عشان يضيفك:\n{uid}")
            return
        await send(chat_id, HELP)
        return

    if text.startswith("/id"):
        await send(chat_id, f"رقمك: {uid}")
        return

    if text.startswith("/allow") or text.startswith("/deny") or text.startswith("/users"):
        if uid != ADMIN_ID:
            await send(chat_id, "الأمر ده للأدمن بس.")
            return
        parts = text.split()
        if text.startswith("/users"):
            names = "\n".join(f"• {i}" for i in sorted(STATE["allowed"]))
            await send(chat_id, f"المسموح لهم:\n{names}")
            return
        if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
            await send(chat_id, "الطريقة: /allow 123456789\n(الرقم بيظهر للشخص لما يبعت /id)")
            return
        target = int(parts[1])
        if text.startswith("/allow"):
            STATE["allowed"].add(target)
            await save_allow()
            await send(chat_id, f"تمام، ضفت {target}.")
        else:
            STATE["allowed"].discard(target)
            await save_allow()
            await send(chat_id, f"شلت {target}.")
        return

    if not is_allowed(uid):
        await send(chat_id, f"البوت ده خاص. ابعت رقمك ده للأدمن عشان يضيفك:\n{uid}")
        return

    match = URL_RE.search(text)
    if not match:
        await send(chat_id, "ابعتلي لينك وأنا هنزّلهولك. /help للتفاصيل.")
        return

    url = match.group(0)
    pid = uuid.uuid4().hex[:8]
    PENDING[pid] = url
    if len(PENDING) > 500:
        PENDING.clear()
        PENDING[pid] = url
    await send(chat_id, "عايز إيه من اللينك ده؟",
               keyboard=[[
                   {"text": "🎬 فيديو (أفضل جودة)", "callback_data": f"dl:video:{pid}"},
                   {"text": "🎵 صوت بس", "callback_data": f"dl:audio:{pid}"},
               ], [
                   {"text": "📉 فيديو جودة أقل (أصغر)", "callback_data": f"dl:low:{pid}"},
               ]])


async def handle_callback(cb):
    uid = (cb.get("from") or {}).get("id")
    data = cb.get("data") or ""
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    if not uid or not chat_id:
        return
    try:
        await api("answerCallbackQuery", {"callback_query_id": cb["id"]})
    except Exception:
        pass
    if not is_allowed(uid):
        await send(chat_id, f"البوت ده خاص. ابعت رقمك ده للأدمن:\n{uid}")
        return
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "dl":
        return
    kind = parts[1] if parts[1] in ("video", "audio", "low") else "video"
    asyncio.create_task(handle_download(chat_id, uid, parts[2], kind))


async def webhook(request):
    if request.match_info.get("secret") != SECRET_PATH:
        return web.Response(status=403, text="forbidden")
    try:
        update = await request.json()
    except Exception:
        return web.Response(status=400)
    STATE["updates"] += 1
    STATE["last_update_at"] = time.time()
    uid = ((update.get("message") or {}).get("from") or
           (update.get("callback_query") or {}).get("from") or {}).get("id")
    if uid == ADMIN_ID:
        STATE["last_from_admin"] = time.time()
    asyncio.create_task(_dispatch(update))
    return web.Response(text="ok")


async def _dispatch(update):
    try:
        if "message" in update:
            await handle_message(update["message"])
        elif "callback_query" in update:
            await handle_callback(update["callback_query"])
    except Exception as exc:  # pragma: no cover
        log.exception("dispatch failed: %s", exc)


async def status(request):
    return web.json_response({
        "ok": True,
        "bot": STATE["bot_username"],
        "webhook_set": STATE["webhook_ok"],
        "webhook_error": STATE["webhook_error"],
        "updates_received": STATE["updates"],
        "last_update_at": STATE["last_update_at"],
        "heard_from_admin": STATE["last_from_admin"] is not None,
        "allowed_users": len(STATE["allowed"]),
        "max_upload_mb": MAX_UPLOAD_MB,
        "youtube_probe": STATE["youtube_probe"],
    })


SECRET_PATH = uuid.uuid4().hex


def _probe_sync():
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "socket_timeout": 20, "retries": 1}
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info("https://www.youtube.com/watch?v=jNQXAC9IVRw", download=False)
    return "ok:" + (info.get("title") or "")[:40]


async def _probe():
    try:
        STATE["youtube_probe"] = await asyncio.to_thread(_probe_sync)
    except Exception as exc:
        STATE["youtube_probe"] = "fail:" + str(exc).split("\n")[0][:160]
    log.info("youtube probe: %s", STATE["youtube_probe"])


async def on_startup(app):
    global SECRET_PATH
    if not BOT_TOKEN:
        log.error("BOT_TOKEN missing")
        return
    me = await api("getMe", {})
    STATE["bot_username"] = ((me.get("result") or {}).get("username"))
    log.info("bot is @%s", STATE["bot_username"])
    if PUBLIC_URL:
        SECRET_PATH = uuid.uuid4().hex
        hook = f"{PUBLIC_URL}/webhook/{SECRET_PATH}"
        res = await api("setWebhook", {"url": hook, "allowed_updates": ["message", "callback_query"],
                                       "drop_pending_updates": False})
        STATE["webhook_ok"] = bool(res.get("ok"))
        STATE["webhook_error"] = None if res.get("ok") else res.get("description")
        log.info("setWebhook %s", "ok" if res.get("ok") else res.get("description"))
        if not res.get("ok"):
            # retry once; the service URL may not be live yet on the first boot
            await asyncio.sleep(10)
            res = await api("setWebhook", {"url": hook, "allowed_updates": ["message", "callback_query"]})
            STATE["webhook_ok"] = bool(res.get("ok"))
            STATE["webhook_error"] = None if res.get("ok") else res.get("description")
    asyncio.create_task(_probe())
    await load_allow()
    await send(ADMIN_ID, "✅ البوت شغال. ابعتلي أي لينك.")


def main():
    app = web.Application()
    app.router.add_get("/", status)
    app.router.add_get("/status", status)
    app.router.add_get("/healthz", lambda r: web.Response(text="ok"))
    app.router.add_post("/webhook/{secret}", webhook)
    app.on_startup.append(on_startup)
    log.info("listening on %s", PORT)
    web.run_app(app, host="0.0.0.0", port=PORT, access_log=None)


if __name__ == "__main__":
    main()
