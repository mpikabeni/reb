import asyncio, logging, os, shutil, tempfile
from pathlib import Path

import asyncpg
from aiohttp import web
from pyrogram import Client, filters, idle
from pyrogram.types import InlineKeyboardButton as B, InlineKeyboardMarkup as KB

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bot")

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
DATABASE_URL = os.environ["DATABASE_URL"]
PORT = int(os.getenv("PORT", "10000"))

# Une seule boucle asyncio, créée AVANT le Client (sinon Pyrogram n'en voit pas la même)
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

# max_concurrent_transmissions : téléchargement/envoi en parallèle (plus rapide)
app = Client("videobot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN,
             in_memory=True, max_concurrent_transmissions=4)
pool: asyncpg.Pool
lock = asyncio.Semaphore(1)  # un seul traitement à la fois (économise la RAM/CPU)

SUB_EXT = (".srt", ".ass", ".ssa", ".vtt")
# Bot 100 % personnel : tout ce qui ne vient pas de OWNER_ID est ignoré en silence
owner = filters.user(OWNER_ID) & filters.private


async def _is_video(_, __, m):
    return bool(m.video or (m.document and (m.document.mime_type or "").startswith("video/")))

is_video = filters.create(_is_video)


def menu(mid: int) -> KB:
    return KB([
        [B("🗜 360p", f"c360:{mid}"), B("🗜 480p", f"c480:{mid}"), B("🗜 720p", f"c720:{mid}")],
        [B("🔇 Retirer l'audio", f"noaudio:{mid}"), B("🚫 Retirer sous-titres", f"nosub:{mid}")],
        [B("🔊 Ajouter / remplacer audio", f"addaudio:{mid}")],
        [B("💬 Ajouter sous-titres", f"subsoft:{mid}"), B("🔥 Sous-titres incrustés", f"subhard:{mid}")],
    ])


BASE = ["-map_metadata", "0", "-threads", "0"]


def build_args(action: str, ext: str) -> list[str]:
    # Sortie toujours en .mkv : garde les sous-titres, toutes les pistes, copie ultra rapide
    if action.startswith("c") and action[1:].isdigit():
        h = int(action[1:])
        return ["-i", "in.mkv", "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?", *BASE,
                "-vf", f"scale=-2:'min({h},ih)':flags=fast_bilinear", "-pix_fmt", "yuv420p",
                "-c:v", "libx264", "-preset", "superfast", "-crf", "28",
                "-c:a", "aac", "-b:a", "96k", "-c:s", "copy", "out.mkv"]
    if action == "noaudio":      # copie pure, quasi instantané
        return ["-i", "in.mkv", "-map", "0:v", "-map", "0:s?", "-map", "0:t?", *BASE,
                "-c", "copy", "out.mkv"]
    if action == "nosub":        # copie pure, quasi instantané
        return ["-i", "in.mkv", "-map", "0:v", "-map", "0:a?", "-map", "0:t?", *BASE,
                "-c", "copy", "out.mkv"]
    if action == "addaudio":     # vidéo copiée, seul l'audio est encodé
        return ["-i", "in.mkv", "-i", f"extra{ext}", "-map", "0:v:0", "-map", "1:a:0", "-map", "0:s?",
                *BASE, "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-c:s", "copy",
                "-shortest", "out.mkv"]
    if action == "subhard":      # réencodage obligatoire
        return ["-i", "in.mkv", "-vf", f"subtitles=extra{ext}", "-map", "0:v:0", "-map", "0:a?", *BASE,
                "-c:v", "libx264", "-preset", "superfast", "-crf", "23", "-c:a", "copy", "out.mkv"]
    raise ValueError(action)


async def fetch(c, msg, dest: Path):
    path = Path(await c.download_media(msg, file_name=str(dest)))
    if path != dest:
        path.rename(dest)


async def count_subs(tmp: Path) -> int:
    p = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-select_streams", "s", "-show_entries", "stream=index",
        "-of", "csv=p=0", "in.mkv", cwd=tmp, stdout=asyncio.subprocess.PIPE)
    out, _ = await p.communicate()
    return len([l for l in out.decode().split() if l.strip()])


async def run_job(c, chat_id, mid, action, extra=None):
    status = await c.send_message(chat_id, "⏳ En file d'attente…")
    tmp = Path(tempfile.mkdtemp(prefix="job_"))
    in_size = out_size = 0
    state = "ok"
    try:
        async with lock:
            await status.edit_text("⬇️ Téléchargement…")
            vmsg = await c.get_messages(chat_id, mid)
            media = vmsg.video or vmsg.document
            stem = Path(getattr(media, "file_name", None) or "video").stem
            ext = ""
            jobs = [fetch(c, vmsg, tmp / "in.mkv")]
            if extra:
                emsg, ext = extra
                jobs.append(fetch(c, emsg, tmp / f"extra{ext}"))
            await asyncio.gather(*jobs)          # vidéo + fichier extra en parallèle
            in_size = (tmp / "in.mkv").stat().st_size

            await status.edit_text("⚙️ Traitement…")
            if action == "subsoft":
                n = await count_subs(tmp)        # index de la nouvelle piste de sous-titres
                codec = "ass" if ext in (".ass", ".ssa") else "srt"
                args = ["-i", "in.mkv", "-i", f"extra{ext}", "-map", "0", "-map", "1:0", *BASE,
                        "-c", "copy", f"-c:s:{n}", codec, "out.mkv"]
            else:
                args = build_args(action, ext)
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", *args,
                cwd=tmp, stderr=asyncio.subprocess.PIPE)
            _, err = await proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(err.decode(errors="ignore")[-700:])

            out = tmp / "out.mkv"
            out_size = out.stat().st_size
            await status.edit_text("⬆️ Envoi…")
            await c.send_document(chat_id, str(out), force_document=True,
                                  file_name=f"{stem}_{action}.mkv", reply_to_message_id=mid,
                                  caption=f"✅ {in_size/1e6:.1f} Mo → {out_size/1e6:.1f} Mo")
        await status.delete()
    except Exception as e:
        state = "error"
        log.exception("job failed")
        await status.edit_text(f"❌ Erreur :\n{str(e)[-700:]}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            await pool.execute(
                "INSERT INTO jobs(user_id,action,in_size,out_size,status) VALUES($1,$2,$3,$4,$5)",
                OWNER_ID, action, in_size, out_size, state)
        except Exception:
            log.exception("db log failed")


@app.on_message(filters.command(["start", "help"]) & owner)
async def start(_, m):
    await m.reply_text("👋 Envoie-moi une vidéo : je peux la compresser, ajouter/retirer "
                       "l'audio et les sous-titres. Sortie en .mkv")


@app.on_message(owner & is_video)
async def on_video(_, m):
    await m.reply_text("Que veux-tu faire avec cette vidéo ?", reply_markup=menu(m.id), quote=True)


@app.on_callback_query(filters.user(OWNER_ID))
async def on_cb(c, q):
    action, mid = q.data.split(":")
    mid = int(mid)
    chat_id = q.message.chat.id
    if action in ("addaudio", "subsoft", "subhard"):
        await pool.execute(
            """INSERT INTO pending(user_id,chat_id,msg_id,action) VALUES($1,$2,$3,$4)
               ON CONFLICT (user_id) DO UPDATE SET chat_id=$2,msg_id=$3,action=$4,created_at=now()""",
            q.from_user.id, chat_id, mid, action)
        if action == "subhard":
            await q.message.edit_text("Envoie maintenant le fichier de sous-titres (.srt, .ass, .vtt) 💬")
        else:
            await q.message.edit_text(
                "Envoie maintenant le fichier audio 🔊" if action == "addaudio"
                else "Envoie maintenant le fichier de sous-titres (.srt, .ass, .vtt) 💬")
    else:
        await q.message.edit_text("🚀 C'est parti")
        asyncio.create_task(run_job(c, chat_id, mid, action))
    await q.answer()


@app.on_message(owner & ~is_video & (filters.audio | filters.voice | filters.document))
async def on_extra(c, m):
    row = await pool.fetchrow("SELECT chat_id,msg_id,action FROM pending WHERE user_id=$1", m.from_user.id)
    if not row:
        return await m.reply_text("Envoie d'abord une vidéo 🎬")
    if row["action"] == "addaudio":
        if m.voice:
            ext = ".ogg"
        elif m.audio:
            ext = Path(m.audio.file_name or "").suffix or ".m4a"
        else:
            ext = Path(m.document.file_name or "").suffix or ".m4a"
    else:
        ext = Path((m.document.file_name if m.document else "") or "").suffix.lower()
        if ext not in SUB_EXT:
            return await m.reply_text("Il me faut un fichier .srt, .ass ou .vtt")
    await pool.execute("DELETE FROM pending WHERE user_id=$1", m.from_user.id)
    asyncio.create_task(run_job(c, row["chat_id"], row["msg_id"], row["action"], (m, ext.lower())))


@app.on_message(filters.private, group=-1)
async def debug_log(_, m):
    uid = m.from_user.id if m.from_user else None
    log.info("Message reçu de user_id=%s (OWNER_ID attendu=%s)", uid, OWNER_ID)


async def health(_):
    return web.Response(text="ok")


async def main():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=3,
                                     max_inactive_connection_lifetime=30)
    await pool.execute("""CREATE TABLE IF NOT EXISTS pending(
        user_id BIGINT PRIMARY KEY, chat_id BIGINT, msg_id INT, action TEXT,
        created_at TIMESTAMPTZ DEFAULT now())""")
    await pool.execute("""CREATE TABLE IF NOT EXISTS jobs(
        id SERIAL PRIMARY KEY, user_id BIGINT, action TEXT, in_size BIGINT,
        out_size BIGINT, status TEXT, created_at TIMESTAMPTZ DEFAULT now())""")

    web_app = web.Application()
    web_app.router.add_get("/", health)
    web_app.router.add_get("/health", health)
    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    await app.start()
    me = await app.get_me()
    log.info("Bot démarré : @%s | OWNER_ID=%s", me.username, OWNER_ID)
    await idle()
    await app.stop()


if __name__ == "__main__":
    loop.run_until_complete(main())
