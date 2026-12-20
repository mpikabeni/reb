"""Serveur d'encodage dédié : prend les tâches lourdes dans Neon (table heavy_jobs),
télécharge la vidéo depuis Telegram, l'encode, puis renvoie le fichier à l'utilisateur."""
import asyncio, logging, os, shutil, tempfile, time
from pathlib import Path

import aiohttp
import asyncpg
from aiohttp import web
from pyrogram import Client, idle

from common import HEAVY_DDL, build_args, fetch, fmt, progress_cb, run_ffmpeg

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("encoder")

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
DATABASE_URL = os.environ["DATABASE_URL"]
PORT = int(os.getenv("PORT", "10000"))
SELF_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")  # fourni par Render

loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

# no_updates : l'encodeur n'écoute pas les messages (c'est le rôle du bot), il envoie seulement
app = Client("encoder", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN,
             in_memory=True, no_updates=True, max_concurrent_transmissions=4)
pool: asyncpg.Pool
wake = asyncio.Event()


async def keepalive():
    """Pendant un encodage, Render (offre gratuite) coupe le service après 15 min sans
    requête entrante : on s'appelle soi-même pour rester éveillé."""
    if not SELF_URL:
        return
    async with aiohttp.ClientSession() as s:
        while True:
            await asyncio.sleep(240)
            try:
                async with s.get(f"{SELF_URL}/health", timeout=aiohttp.ClientTimeout(total=20)) as r:
                    await r.read()
            except Exception:
                pass


async def claim():
    return await pool.fetchrow(
        """UPDATE heavy_jobs SET status='running', attempts=attempts+1, started_at=now()
           WHERE id=(SELECT id FROM heavy_jobs WHERE status='queued'
                     ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
           RETURNING *""")


async def process(job):
    chat_id, mid, action = job["chat_id"], job["video_msg_id"], job["action"]
    # on apprend au client où trouver ce chat (identifiant d'accès transmis par le bot)
    await app.storage.update_peers([(chat_id, job["access_hash"], "user", None, None)])
    try:
        status = await app.get_messages(chat_id, job["status_msg_id"])
    except Exception:
        status = await app.send_message(chat_id, "⚙️ Encodage…")

    tmp = Path(tempfile.mkdtemp(prefix="enc_"))
    ka = asyncio.create_task(keepalive())
    in_size = out_size = 0
    state = "ok"
    try:
        t0 = time.monotonic()
        vmsg = await app.get_messages(chat_id, mid)
        media = vmsg.video or vmsg.document
        if not media:
            raise RuntimeError("Vidéo introuvable (message supprimé ?)")
        stem = Path(getattr(media, "file_name", None) or "video").stem
        ext = job["extra_ext"] or ""
        jobs = [fetch(app, vmsg, tmp / "in.mkv", progress_cb(status, "⬇️ Téléchargement"))]
        if job["extra_msg_id"]:
            emsg = await app.get_messages(chat_id, job["extra_msg_id"])
            jobs.append(fetch(app, emsg, tmp / f"extra{ext}"))
        await asyncio.gather(*jobs)
        in_size = (tmp / "in.mkv").stat().st_size
        t1 = time.monotonic()

        await status.edit_text("🗜 Réencodage sur le serveur dédié… (peut être long)")
        await run_ffmpeg(tmp, build_args(action, ext))
        t2 = time.monotonic()

        out = tmp / "out.mkv"
        out_size = out.stat().st_size
        await app.send_document(
            chat_id, str(out), force_document=True, file_name=f"{stem}_{action}.mkv",
            reply_to_message_id=mid, progress=progress_cb(status, "⬆️ Envoi"),
            caption=(f"✅ {in_size / 1e6:.1f} Mo → {out_size / 1e6:.1f} Mo\n"
                     f"⬇️ {fmt(t1 - t0)} · 🗜 {fmt(t2 - t1)} · ⬆️ {fmt(time.monotonic() - t2)}"))
        await status.delete()
        await pool.execute("UPDATE heavy_jobs SET status='done' WHERE id=$1", job["id"])
    except Exception as e:
        state = "error"
        log.exception("encode failed")
        await pool.execute("UPDATE heavy_jobs SET status='error', error=$2 WHERE id=$1",
                           job["id"], str(e)[-500:])
        try:
            await status.edit_text(f"❌ Erreur d'encodage :\n{str(e)[-700:]}")
        except Exception:
            pass
    finally:
        ka.cancel()
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            await pool.execute(
                "INSERT INTO jobs(user_id,action,in_size,out_size,status) VALUES($1,$2,$3,$4,$5)",
                OWNER_ID, action, in_size, out_size, state)
        except Exception:
            log.exception("db log failed")


async def worker_loop():
    # tâches restées « running » après un redémarrage : on les remet en file (2 essais max)
    await pool.execute("""UPDATE heavy_jobs SET status=CASE WHEN attempts>=2 THEN 'error' ELSE 'queued' END
                          WHERE status='running'""")
    while True:
        wake.clear()
        job = await claim()
        if job:
            log.info("Tâche %s : %s", job["id"], job["action"])
            await process(job)
            continue
        log.info("File vide, en veille (réveil par le bot)")
        await wake.wait()        # aucune requête à Neon tant qu'il n'y a rien à faire


async def health(_):
    return web.Response(text="ok")


async def on_wake(_):
    wake.set()
    return web.Response(text="ok")


async def main():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=3,
                                     max_inactive_connection_lifetime=30)
    await pool.execute("""CREATE TABLE IF NOT EXISTS jobs(
        id SERIAL PRIMARY KEY, user_id BIGINT, action TEXT, in_size BIGINT,
        out_size BIGINT, status TEXT, created_at TIMESTAMPTZ DEFAULT now())""")
    await pool.execute(HEAVY_DDL)

    web_app = web.Application()
    web_app.router.add_get("/", health)
    web_app.router.add_get("/health", health)
    web_app.router.add_get("/wake", on_wake)
    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    await app.start()
    me = await app.get_me()
    log.info("Encodeur démarré (bot @%s)", me.username)
    task = asyncio.create_task(worker_loop())
    await idle()
    task.cancel()
    await app.stop()


if __name__ == "__main__":
    loop.run_until_complete(main())
