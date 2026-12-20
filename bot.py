import asyncio, json, logging, os, shutil, tempfile, time
from pathlib import Path

import asyncpg
from aiohttp import web
from pyrogram import Client, filters, idle
from pyrogram.types import BotCommand, InlineKeyboardButton as B, InlineKeyboardMarkup as KB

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
        [B("📄 Extraire les sous-titres", f"extsub:{mid}")],
        [B("💬 Ajouter sous-titres", f"subsoft:{mid}"), B("🔥 Incrustés (lent)", f"subhard:{mid}")],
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
    if action == "subsoft":      # copie pure : on ajoute juste la piste (sera s:0)
        codec = "ass" if ext in (".ass", ".ssa") else "srt"
        return ["-i", "in.mkv", "-i", f"extra{ext}", "-map", "0:v", "-map", "0:a?", "-map", "1:0",
                "-map", "0:s?", "-map", "0:t?", *BASE, "-c", "copy", "-c:s:0", codec, "out.mkv"]
    if action == "subhard":      # réencodage obligatoire
        return ["-i", "in.mkv", "-vf", f"subtitles=extra{ext}", "-map", "0:v:0", "-map", "0:a?", *BASE,
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26", "-c:a", "copy", "out.mkv"]
    raise ValueError(action)


def fmt(sec: float) -> str:
    return f"{sec:.0f}s" if sec < 60 else f"{int(sec // 60)}min{int(sec % 60):02d}s"


def progress_cb(status, label):
    last = [0.0]

    async def cb(cur, total):
        now = time.monotonic()
        if cur < total and now - last[0] < 4:
            return
        last[0] = now
        try:
            await status.edit_text(f"{label} {cur * 100 / max(total, 1):.0f}%  "
                                   f"({cur / 1e6:.0f}/{total / 1e6:.0f} Mo)")
        except Exception:
            pass
    return cb


async def fetch(c, msg, dest: Path, progress=None):
    path = Path(await c.download_media(msg, file_name=str(dest), progress=progress))
    if path != dest:
        path.rename(dest)


TEXT_CODECS = {"subrip": "srt", "srt": "srt", "webvtt": "srt", "mov_text": "srt",
               "text": "srt", "ass": "ass", "ssa": "ass"}


async def extract_subs(c, chat_id, mid, tmp: Path, stem: str, status):
    await status.edit_text("🔎 Recherche des sous-titres…")
    p = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-select_streams", "s",
        "-show_entries", "stream=codec_name:stream_tags=language,title", "-of", "json", "in.mkv",
        cwd=tmp, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, _ = await p.communicate()
    streams = json.loads(out or b"{}").get("streams", [])
    if not streams:
        await c.send_message(chat_id, "ℹ️ Cette vidéo ne contient aucune piste de sous-titres.",
                             reply_to_message_id=mid)
        return

    args, files, skipped = [], [], []
    for i, st in enumerate(streams):
        codec = st.get("codec_name", "?")
        tags = st.get("tags") or {}
        lang = tags.get("language", "und")
        kind = TEXT_CODECS.get(codec)
        if not kind:
            skipped.append(f"piste {i + 1} ({codec}, {lang})")
            continue
        tmp_name = f"sub{i}.{kind}"
        args += ["-map", f"0:s:{i}", "-c:s", kind, tmp_name]
        files.append((tmp_name, f"{stem}.{lang}.{i + 1}.{kind}", f"{lang} {tags.get('title', '')}".strip()))

    if files:
        await status.edit_text("⚙️ Extraction…")
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-i", "in.mkv", *args,
            cwd=tmp, stderr=asyncio.subprocess.PIPE)
        _, err = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(err.decode(errors="ignore")[-700:])
        for tmp_name, send_name, cap in files:
            await c.send_document(chat_id, str(tmp / tmp_name), file_name=send_name,
                                  caption=f"📄 {cap}", reply_to_message_id=mid)
    if skipped:
        await c.send_message(
            chat_id, "⚠️ Sous-titres en image (PGS/DVD), impossibles à extraire en texte :\n- "
            + "\n- ".join(skipped), reply_to_message_id=mid)


async def run_job(c, chat_id, mid, action, extra=None):
    status = await c.send_message(chat_id, "⏳ En file d'attente…")
    tmp = Path(tempfile.mkdtemp(prefix="job_"))
    in_size = out_size = 0
    state = "ok"
    try:
        async with lock:
            t0 = time.monotonic()
            vmsg = await c.get_messages(chat_id, mid)
            media = vmsg.video or vmsg.document
            stem = Path(getattr(media, "file_name", None) or "video").stem
            ext = ""
            jobs = [fetch(c, vmsg, tmp / "in.mkv", progress_cb(status, "⬇️ Téléchargement"))]
            if extra:
                emsg, ext = extra
                jobs.append(fetch(c, emsg, tmp / f"extra{ext}"))
            await asyncio.gather(*jobs)          # vidéo + fichier extra en parallèle
            in_size = (tmp / "in.mkv").stat().st_size
            t1 = time.monotonic()

            if action == "extsub":
                await extract_subs(c, chat_id, mid, tmp, stem, status)
                await status.delete()
                return

            slow = action.startswith("c") or action == "subhard"
            await status.edit_text("⚙️ Réencodage (lent sur serveur gratuit)…" if slow
                                   else "⚙️ Traitement (copie rapide)…")
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
                *build_args(action, ext), cwd=tmp, stderr=asyncio.subprocess.PIPE)
            _, err = await proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(err.decode(errors="ignore")[-700:])
            t2 = time.monotonic()

            out = tmp / "out.mkv"
            out_size = out.stat().st_size
            await c.send_document(
                chat_id, str(out), force_document=True,
                file_name=f"{stem}_{action}.mkv", reply_to_message_id=mid,
                progress=progress_cb(status, "⬆️ Envoi"),
                caption=(f"✅ {in_size / 1e6:.1f} Mo → {out_size / 1e6:.1f} Mo\n"
                         f"⬇️ {fmt(t1 - t0)} · ⚙️ {fmt(t2 - t1)} · ⬆️ {fmt(time.monotonic() - t2)}"))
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


COMMANDS = [
    ("menu", "Afficher toutes les actions pour la dernière vidéo"),
    ("compresser", "Compresser (360p / 480p / 720p)"),
    ("sans_audio", "Retirer l'audio"),
    ("sans_soustitres", "Retirer les sous-titres"),
    ("ajouter_audio", "Ajouter ou remplacer l'audio"),
    ("ajouter_soustitres", "Ajouter des sous-titres (piste)"),
    ("incruster", "Incruster des sous-titres dans l'image (lent)"),
    ("extraire", "Extraire les sous-titres en fichiers"),
    ("historique", "Voir les 10 derniers traitements"),
    ("help", "Aide"),
]
CMD_ACTION = {"sans_audio": "noaudio", "sans_soustitres": "nosub", "ajouter_audio": "addaudio",
              "ajouter_soustitres": "subsoft", "incruster": "subhard", "extraire": "extsub"}
PROMPTS = {"addaudio": "Envoie maintenant le fichier audio 🔊",
           "subsoft": "Envoie maintenant le fichier de sous-titres (.srt, .ass, .vtt) 💬",
           "subhard": "Envoie maintenant le fichier de sous-titres (.srt, .ass, .vtt) 💬"}


async def target_video(m):
    """Vidéo visée : celle à laquelle on répond, sinon la dernière envoyée."""
    r = m.reply_to_message
    if r and (r.video or (r.document and (r.document.mime_type or "").startswith("video/"))):
        return r.id
    return await pool.fetchval("SELECT msg_id FROM last_video WHERE user_id=$1 AND chat_id=$2",
                               m.from_user.id, m.chat.id)


@app.on_message(filters.command(["start", "help"]) & owner)
async def start(_, m):
    lines = "\n".join(f"/{n} - {d}" for n, d in COMMANDS)
    await m.reply_text("👋 Envoie-moi une vidéo, puis choisis une action (boutons ou commandes).\n"
                       "Réponds à une vidéo avec une commande pour la viser, sinon c'est la "
                       "dernière vidéo envoyée. Sortie en .mkv\n\n" + lines)


@app.on_message(filters.command("menu") & owner)
async def cmd_menu(_, m):
    mid = await target_video(m)
    if not mid:
        return await m.reply_text("Envoie d'abord une vidéo 🎬")
    await m.reply_text("Que veux-tu faire avec cette vidéo ?", reply_markup=menu(mid))


@app.on_message(filters.command("compresser") & owner)
async def cmd_compress(_, m):
    mid = await target_video(m)
    if not mid:
        return await m.reply_text("Envoie d'abord une vidéo 🎬")
    await m.reply_text("Quelle qualité ?", reply_markup=KB([[
        B("360p", f"c360:{mid}"), B("480p", f"c480:{mid}"), B("720p", f"c720:{mid}")]]))


@app.on_message(filters.command(list(CMD_ACTION)) & owner)
async def cmd_action(c, m):
    action = CMD_ACTION[m.command[0].lower()]
    mid = await target_video(m)
    if not mid:
        return await m.reply_text("Envoie d'abord une vidéo 🎬 (ou réponds à une vidéo avec la commande).")
    if action in PROMPTS:
        await pool.execute(
            """INSERT INTO pending(user_id,chat_id,msg_id,action) VALUES($1,$2,$3,$4)
               ON CONFLICT (user_id) DO UPDATE SET chat_id=$2,msg_id=$3,action=$4,created_at=now()""",
            m.from_user.id, m.chat.id, mid, action)
        await m.reply_text(PROMPTS[action])
    else:
        await m.reply_text("🚀 C'est parti")
        asyncio.create_task(run_job(c, m.chat.id, mid, action))


@app.on_message(filters.command("historique") & owner)
async def cmd_history(_, m):
    rows = await pool.fetch("SELECT action,in_size,out_size,status,created_at FROM jobs "
                            "ORDER BY id DESC LIMIT 10")
    if not rows:
        return await m.reply_text("Aucun traitement pour l'instant.")
    lines = [f"{'✅' if r['status'] == 'ok' else '❌'} {r['action']} · "
             f"{r['in_size'] / 1e6:.0f}→{r['out_size'] / 1e6:.0f} Mo · "
             f"{r['created_at']:%d/%m %H:%M}" for r in rows]
    await m.reply_text("🕘 Derniers traitements :\n" + "\n".join(lines))


@app.on_message(owner & is_video)
async def on_video(_, m):
    await pool.execute(
        """INSERT INTO last_video(user_id,chat_id,msg_id) VALUES($1,$2,$3)
           ON CONFLICT (user_id) DO UPDATE SET chat_id=$2,msg_id=$3""",
        m.from_user.id, m.chat.id, m.id)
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

    await pool.execute("""CREATE TABLE IF NOT EXISTS last_video(
        user_id BIGINT PRIMARY KEY, chat_id BIGINT, msg_id INT)""")

    web_app = web.Application()
    web_app.router.add_get("/", health)
    web_app.router.add_get("/health", health)
    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    await app.start()
    await app.set_bot_commands([BotCommand(n, d) for n, d in COMMANDS])
    me = await app.get_me()
    log.info("Bot démarré : @%s | OWNER_ID=%s", me.username, OWNER_ID)
    await idle()
    await app.stop()


if __name__ == "__main__":
    loop.run_until_complete(main())
