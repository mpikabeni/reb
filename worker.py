"""Serveur d'encodage dédié : prend les tâches lourdes dans Neon (table heavy_jobs),
télécharge la vidéo depuis Telegram, l'encode, puis renvoie le fichier à l'utilisateur."""
import asyncio, hmac, logging, os, shutil, tempfile, time
from pathlib import Path

import aiohttp
import asyncpg
from aiohttp import web
from pyrogram import Client, idle
from pyrogram.enums import ParseMode

from common import (HEAVY_DDL, Status, build_args, cancel_key, esc, fetch, probe_duration,
                    run_ffmpeg, steps_for, summary, title_of)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("encoder")

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
DATABASE_URL = os.environ["DATABASE_URL"]
PORT = int(os.getenv("PORT", "10000"))
SELF_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")  # fourni par Render
CANCEL_KEY = cancel_key(BOT_TOKEN)

loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

# no_updates : l'encodeur n'écoute pas les messages (c'est le rôle du bot), il envoie seulement
app = Client("encoder", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN,
             in_memory=True, no_updates=True, max_concurrent_transmissions=4,
             parse_mode=ParseMode.HTML)
pool: asyncpg.Pool
wake = asyncio.Event()
CURRENT = {"id": None, "task": None}     # tâche en cours (pour le bouton « Annuler »)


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
        msg = await app.get_messages(chat_id, job["status_msg_id"])
        if getattr(msg, "empty", False):
            raise ValueError("message d'état supprimé")
    except Exception:
        msg = await app.send_message(chat_id, "⚙️ Encodage…")
        await pool.execute("UPDATE heavy_jobs SET status_msg_id=$2 WHERE id=$1", job["id"], msg.id)

    st = Status(msg, title_of(action), steps_for(action))
    await st.start()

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
        jobs = [fetch(app, vmsg, tmp / "in.mkv", st.cb)]
        if job["extra_msg_id"]:
            emsg = await app.get_messages(chat_id, job["extra_msg_id"])
            jobs.append(fetch(app, emsg, tmp / f"extra{ext}"))
        await asyncio.gather(*jobs)
        in_size = (tmp / "in.mkv").stat().st_size
        t1 = time.monotonic()

        await st.step(1, "Serveur dédié : ça peut être long, tu peux fermer Telegram")
        dur = await probe_duration(tmp)
        await run_ffmpeg(tmp, build_args(action, ext), st.set_ratio, dur)
        t2 = time.monotonic()

        out = tmp / "out.mkv"
        out_size = out.stat().st_size
        await st.step(2)
        sent = await app.send_document(
            chat_id, str(out), force_document=True, file_name=f"{stem}_{action}.mkv",
            reply_to_message_id=mid, progress=st.cb, parse_mode=ParseMode.HTML,
            caption=summary(in_size, out_size, t1 - t0, t2 - t1, None, "🗜"))
        t3 = time.monotonic()
        try:   # on complète la légende avec le vrai temps d'envoi
            await sent.edit_caption(summary(in_size, out_size, t1 - t0, t2 - t1, t3 - t2, "🗜"),
                                    parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await st.delete()
        await pool.execute("UPDATE heavy_jobs SET status='done' WHERE id=$1", job["id"])
    except asyncio.CancelledError:
        state = "cancelled"
        log.info("Tâche %s annulée", job["id"])
        await pool.execute("UPDATE heavy_jobs SET status='cancelled' WHERE id=$1", job["id"])
        await st.finish("🚫 <b>Encodage annulé</b>\n<i>Rien n'a été envoyé.</i>")
    except Exception as e:
        state = "error"
        log.exception("encode failed")
        await pool.execute("UPDATE heavy_jobs SET status='error', error=$2 WHERE id=$1",
                           job["id"], str(e)[-500:])
        await st.finish(f"❌ <b>Erreur d'encodage</b>\n<code>{esc(str(e)[-700:])}</code>")
    finally:
        st.stop()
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
            # la tâche tourne à part pour que le bouton « Annuler » puisse l'interrompre
            task = asyncio.create_task(process(job))
            CURRENT.update(id=job["id"], task=task)
            await asyncio.wait({task})
            CURRENT.update(id=None, task=None)
            if task.cancelled():
                await pool.execute("UPDATE heavy_jobs SET status='cancelled' "
                                   "WHERE id=$1 AND status='running'", job["id"])
            elif task.exception():
                log.error("process crashed", exc_info=task.exception())
                await pool.execute("UPDATE heavy_jobs SET status='error', error=$2 WHERE id=$1",
                                   job["id"], str(task.exception())[-500:])
            continue
        log.info("File vide, en veille (réveil par le bot)")
        await wake.wait()        # aucune requête à Neon tant qu'il n'y a rien à faire


async def health(_):
    return web.Response(text="ok")


async def on_wake(_):
    wake.set()
    return web.Response(text="ok")


async def on_cancel(req):
    """Appelé par le bot quand tu appuies sur « Annuler » pendant un encodage."""
    if not hmac.compare_digest(req.query.get("key", ""), CANCEL_KEY):
        return web.Response(status=403, text="forbidden")
    try:
        jid = int(req.query.get("id", "0"))
    except ValueError:
        return web.Response(status=400, text="bad id")
    task = CURRENT["task"]
    if CURRENT["id"] == jid and task and not task.done():
        task.cancel()
        return web.Response(text="ok")
    return web.Response(text="none")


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
    web_app.router.add_get("/cancel", on_cancel)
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
