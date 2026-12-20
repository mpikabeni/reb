import asyncio, json, logging, os, shutil, tempfile, time
from pathlib import Path

import aiohttp
import asyncpg
from aiohttp import web
from pyrogram import Client, filters, idle
from pyrogram.enums import ParseMode
from pyrogram.types import BotCommand, InlineKeyboardButton as B, InlineKeyboardMarkup as KB

from common import (HEAVY_DDL, LINE, SPIN, Status, build_args, cancel_key, cancel_kb, clock, esc,
                    fetch, is_heavy, new_loop, probe_duration, run_ffmpeg, safe_edit, steps_for,
                    summary, title_of)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bot")

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
DATABASE_URL = os.environ["DATABASE_URL"]
PORT = int(os.getenv("PORT", "10000"))
# URL du serveur d'encodage (optionnel). Vide = tout est encodé ici, comme avant.
WORKER_URL = os.getenv("WORKER_URL", "").rstrip("/")
CANCEL_KEY = cancel_key(BOT_TOKEN)
SELF_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")  # fourni par Render
KEEPALIVE = os.getenv("KEEPALIVE", "1") != "0"               # mettre KEEPALIVE=0 pour désactiver
# PREWAKE=1 : réveille l'encodeur dès qu'une vidéo arrive (gagne ~1 min), mais consomme des heures Render
PREWAKE = os.getenv("PREWAKE", "0") == "1"

# Une seule boucle asyncio, créée AVANT le Client (sinon Pyrogram n'en voit pas la même)
loop = new_loop()
asyncio.set_event_loop(loop)

# max_concurrent_transmissions : téléchargement/envoi en parallèle (plus rapide)
app = Client("videobot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN,
             in_memory=True, max_concurrent_transmissions=8, parse_mode=ParseMode.HTML)
pool: asyncpg.Pool
lock = asyncio.Semaphore(1)  # un seul traitement à la fois (économise la RAM/CPU)

# Tâches annulables : (chat_id, id du message d'état) -> tâche asyncio
LOCAL: dict[tuple[int, int], asyncio.Task] = {}      # traitements faits ici
WAKE_ANIM: dict[tuple[int, int], asyncio.Task] = {}  # animation « réveil du serveur »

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
        [B("✖️ Fermer", f"close:{mid}")],
    ])


def abort_kb(mid: int) -> KB:
    return KB([[B("✖️ Annuler", f"abort:{mid}")]])


MENU_TEXT = "✨ <b>Que veux-tu faire avec cette vidéo ?</b>"


def describe(m) -> str:
    v = m.video or m.document
    name = getattr(v, "file_name", None) or "video"
    bits = [f"📦 {(getattr(v, 'file_size', 0) or 0) / 1e6:.1f} Mo"]
    if getattr(v, "duration", 0):
        bits.append(f"⏱ {clock(v.duration)}")
    if getattr(v, "width", 0) and getattr(v, "height", 0):
        bits.append(f"📐 {v.width}×{v.height}")
    return f"🎞 <code>{esc(name)}</code>\n" + " · ".join(bits)


TEXT_CODECS = {"subrip": "srt", "srt": "srt", "webvtt": "srt", "mov_text": "srt",
               "text": "srt", "ass": "ass", "ssa": "ass"}


async def extract_subs(c, chat_id, mid, tmp: Path, stem: str, st: Status):
    await st.step(1, "Recherche des pistes de sous-titres…")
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
    for i, s in enumerate(streams):
        codec = s.get("codec_name", "?")
        tags = s.get("tags") or {}
        lang = tags.get("language", "und")
        kind = TEXT_CODECS.get(codec)
        if not kind:
            skipped.append(esc(f"piste {i + 1} ({codec}, {lang})"))
            continue
        tmp_name = f"sub{i}.{kind}"
        args += ["-map", f"0:s:{i}", "-c:s", kind, tmp_name]
        files.append((tmp_name, f"{stem}.{lang}.{i + 1}.{kind}", f"{lang} {tags.get('title', '')}".strip()))

    if files:
        await st.step(1, f"Extraction de {len(files)} piste(s)…")
        await run_ffmpeg(tmp, ["-i", "in.mkv", *args])
        await st.step(2, "Envoi des fichiers…")
        for tmp_name, send_name, cap in files:
            await c.send_document(chat_id, str(tmp / tmp_name), file_name=send_name,
                                  caption=f"📄 {esc(cap)}", reply_to_message_id=mid)
    if skipped:
        await c.send_message(
            chat_id, "⚠️ Sous-titres en image (PGS/DVD), impossibles à extraire en texte :\n- "
            + "\n- ".join(skipped), reply_to_message_id=mid)


async def run_job(c, chat_id, mid, action, extra=None):
    msg = await c.send_message(chat_id, "⏳ Préparation…")
    st = Status(msg, title_of(action), steps_for(action))
    st.note = "En attente de mon tour (un traitement à la fois)…" if lock.locked() else ""
    LOCAL[(chat_id, msg.id)] = asyncio.current_task()
    await st.start()
    tmp = Path(tempfile.mkdtemp(prefix="job_"))
    in_size = out_size = 0
    state = "ok"
    try:
        async with lock:
            await st.step(0)
            t0 = time.monotonic()
            vmsg = await c.get_messages(chat_id, mid)
            media = vmsg.video or vmsg.document
            if not media:
                raise RuntimeError("Vidéo introuvable (message supprimé ?)")
            stem = Path(getattr(media, "file_name", None) or "video").stem
            ext = ""
            jobs = [fetch(c, vmsg, tmp / "in.mkv", st.cb)]
            if extra:
                emsg, ext = extra
                jobs.append(fetch(c, emsg, tmp / f"extra{ext}"))
            await asyncio.gather(*jobs)          # vidéo + fichier extra en parallèle
            in_size = (tmp / "in.mkv").stat().st_size
            t1 = time.monotonic()

            if action == "extsub":
                await extract_subs(c, chat_id, mid, tmp, stem, st)
                await st.delete()
                return

            slow = is_heavy(action)
            await st.step(1, "Réencodage : lent sur un serveur gratuit" if slow
                          else "Copie rapide, quelques secondes")
            dur = await probe_duration(tmp)
            await run_ffmpeg(tmp, build_args(action, ext), st.set_ratio, dur)
            t2 = time.monotonic()

            out = tmp / "out.mkv"
            out_size = out.stat().st_size
            await st.step(2)
            icon = "🗜" if slow else "⚙️"
            sent = await c.send_document(
                chat_id, str(out), force_document=True,
                file_name=f"{stem}_{action}.mkv", reply_to_message_id=mid,
                progress=st.cb, parse_mode=ParseMode.HTML,
                caption=summary(in_size, out_size, t1 - t0, t2 - t1, None, icon))
            t3 = time.monotonic()
            try:   # on complète la légende avec le vrai temps d'envoi
                await sent.edit_caption(summary(in_size, out_size, t1 - t0, t2 - t1, t3 - t2, icon),
                                        parse_mode=ParseMode.HTML)
            except Exception:
                pass
        await st.delete()
    except asyncio.CancelledError:
        state = "cancelled"
        await st.finish("🚫 <b>Annulé</b>\n<i>Rien n'a été envoyé.</i>")
    except Exception as e:
        state = "error"
        log.exception("job failed")
        await st.finish(f"❌ <b>Erreur</b>\n<code>{esc(str(e)[-700:])}</code>")
    finally:
        st.stop()
        LOCAL.pop((chat_id, msg.id), None)
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            await pool.execute(
                "INSERT INTO jobs(user_id,action,in_size,out_size,status) VALUES($1,$2,$3,$4,$5)",
                OWNER_ID, action, in_size, out_size, state)
        except Exception:
            log.exception("db log failed")


async def wake_worker() -> bool:
    """Réveille le serveur d'encodage (il dort sur l'offre gratuite)."""
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as s:
            async with s.get(f"{WORKER_URL}/wake") as r:
                await r.read()
        return True
    except Exception as e:
        log.warning("Réveil de l'encodeur : %s", e)
        return False


_last_prewake = 0.0
BG: set = set()      # garde une référence aux tâches de fond (sinon Python peut les ramasser)


def prewake():
    """Réveille l'encodeur en avance (au plus une fois toutes les 10 min)."""
    global _last_prewake
    if not (WORKER_URL and PREWAKE) or time.monotonic() - _last_prewake < 600:
        return
    _last_prewake = time.monotonic()
    t = asyncio.create_task(wake_worker())
    BG.add(t)
    t.add_done_callback(BG.discard)


def queue_text(action: str, ahead: int) -> str:
    pos = f"🧮 {ahead} tâche(s) avant la tienne" if ahead else "🥇 Tu es en tête de file"
    return f"📥 <b>{title_of(action)}</b>\n{LINE}\n📡 Envoyé au serveur d'encodage\n{pos}"


async def wait_animation(msg, base: str, wake: asyncio.Task, ahead: int):
    """Anime le message pendant que le serveur d'encodage se réveille."""
    await asyncio.wait({wake}, timeout=2)      # s'il est déjà éveillé, pas d'animation inutile
    t0, i = time.monotonic(), 0
    while not wake.done():
        await safe_edit(
            msg, f"{base}\n\n💤 <b>Réveil du serveur</b> {SPIN[i % len(SPIN)]} "
                 f"{clock(time.monotonic() - t0)}\n<i>Il peut dormir jusqu'à ~1 min…</i>",
            cancel_kb(msg.id))
        i += 1
        await asyncio.sleep(2.5)
    if not wake.result():
        await safe_edit(msg, base + "\n\n⚠️ <i>Serveur injoignable pour l'instant : "
                                    "ta tâche reste en file.</i>", cancel_kb(msg.id))
    elif ahead:    # sinon l'encodeur prend la tâche tout de suite et reprend la main sur le message
        await safe_edit(msg, base + "\n\n✅ <i>Serveur prêt, en attente de son tour…</i>",
                        cancel_kb(msg.id))


async def dispatch(c, chat_id, mid, action, extra=None):
    """Tâches lourdes -> file Neon + serveur d'encodage ; le reste -> traité ici."""
    if not (WORKER_URL and is_heavy(action)):
        return await run_job(c, chat_id, mid, action, extra)
    try:
        peer = await c.resolve_peer(chat_id)
        extra_id, ext = (extra[0].id, extra[1]) if extra else (None, "")
        ahead = await pool.fetchval("SELECT count(*) FROM heavy_jobs WHERE status IN ('queued','running')")
        base = queue_text(action, ahead)
        status = await c.send_message(chat_id, base)
        try:
            await status.edit_reply_markup(cancel_kb(status.id))
        except Exception:
            pass
        await pool.execute(
            """INSERT INTO heavy_jobs(chat_id,access_hash,video_msg_id,extra_msg_id,extra_ext,action,status_msg_id)
               VALUES($1,$2,$3,$4,$5,$6,$7)""",
            chat_id, getattr(peer, "access_hash", 0), mid, extra_id, ext, action, status.id)
    except Exception:
        log.exception("envoi à l'encodeur impossible, traitement local")
        return await run_job(c, chat_id, mid, action, extra)
    key = (chat_id, status.id)
    wake = asyncio.create_task(wake_worker())
    anim = asyncio.create_task(wait_animation(status, base, wake, ahead))
    WAKE_ANIM[key] = anim
    anim.add_done_callback(lambda _t, k=key: WAKE_ANIM.pop(k, None))


# ───────────────────────────── Annulation ─────────────────────────────

async def _show_cancelled(chat_id, sid):
    try:
        await app.edit_message_text(chat_id, sid, "🚫 <b>Annulé</b>\n<i>Rien n'a été envoyé.</i>")
    except Exception:
        pass


async def cancel_heavy(chat_id: int, sid: int) -> bool:
    """Annule une tâche confiée au serveur d'encodage (en file ou en cours)."""
    row = await pool.fetchrow(
        "UPDATE heavy_jobs SET status='cancelled' "
        "WHERE chat_id=$1 AND status_msg_id=$2 AND status='queued' RETURNING id", chat_id, sid)
    if row:                                   # pas encore commencée : on la retire de la file
        anim = WAKE_ANIM.pop((chat_id, sid), None)
        if anim:
            anim.cancel()
        await _show_cancelled(chat_id, sid)
        return True
    row = await pool.fetchrow(
        "SELECT id FROM heavy_jobs WHERE chat_id=$1 AND status_msg_id=$2 AND status='running'",
        chat_id, sid)
    if not row:
        return False
    ok = False                                # en cours : on prévient le serveur d'encodage
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
            async with s.get(f"{WORKER_URL}/cancel",
                             params={"id": row["id"], "key": CANCEL_KEY}) as r:
                ok = (await r.text()) == "ok"
    except Exception as e:
        log.warning("Annulation côté encodeur : %s", e)
    if not ok:                                # injoignable : on marque quand même la tâche annulée
        await pool.execute("UPDATE heavy_jobs SET status='cancelled' WHERE id=$1 AND status='running'",
                           row["id"])
        await _show_cancelled(chat_id, sid)
    return True                               # (si ok, c'est l'encodeur qui met le message à jour)


async def cancel_status(chat_id: int, sid: int) -> bool:
    t = LOCAL.get((chat_id, sid))
    if t and not t.done():
        t.cancel()
        return True
    return await cancel_heavy(chat_id, sid)


COMMANDS = [
    ("menu", "Afficher toutes les actions pour la dernière vidéo"),
    ("compresser", "Compresser (360p / 480p / 720p)"),
    ("sans_audio", "Retirer l'audio"),
    ("sans_soustitres", "Retirer les sous-titres"),
    ("ajouter_audio", "Ajouter ou remplacer l'audio"),
    ("ajouter_soustitres", "Ajouter des sous-titres (piste)"),
    ("incruster", "Incruster des sous-titres dans l'image (lent)"),
    ("extraire", "Extraire les sous-titres en fichiers"),
    ("annuler", "Annuler l'attente d'un fichier et les tâches en cours"),
    ("historique", "Voir les 10 derniers traitements"),
    ("help", "Aide"),
]
CMD_ACTION = {"sans_audio": "noaudio", "sans_soustitres": "nosub", "ajouter_audio": "addaudio",
              "ajouter_soustitres": "subsoft", "incruster": "subhard", "extraire": "extsub"}
PROMPTS = {"addaudio": "🔊 <b>Envoie maintenant le fichier audio</b>\n<i>mp3, m4a, ogg, message vocal…</i>",
           "subsoft": "💬 <b>Envoie maintenant le fichier de sous-titres</b>\n<i>.srt · .ass · .vtt</i>",
           "subhard": "🔥 <b>Envoie maintenant le fichier de sous-titres</b>\n"
                      "<i>.srt · .ass · .vtt — ils seront incrustés dans l'image (lent)</i>"}


async def set_pending(user_id, chat_id, mid, action):
    await pool.execute(
        """INSERT INTO pending(user_id,chat_id,msg_id,action) VALUES($1,$2,$3,$4)
           ON CONFLICT (user_id) DO UPDATE SET chat_id=$2,msg_id=$3,action=$4,created_at=now()""",
        user_id, chat_id, mid, action)


async def target_video(m):
    """Vidéo visée : celle à laquelle on répond, sinon la dernière envoyée."""
    r = m.reply_to_message
    if r and (r.video or (r.document and (r.document.mime_type or "").startswith("video/"))):
        return r.id
    return await pool.fetchval("SELECT msg_id FROM last_video WHERE user_id=$1 AND chat_id=$2",
                               m.from_user.id, m.chat.id)


@app.on_message(filters.command(["start", "help"]) & owner)
async def start(_, m):
    lines = "\n".join(f"/{n} — {d}" for n, d in COMMANDS)
    await m.reply_text(
        f"👋 <b>Bienvenue !</b>\n{LINE}\n"
        "🎬 Envoie-moi une vidéo, puis choisis une action (boutons ou commandes).\n"
        "↩️ Réponds à une vidéo avec une commande pour la viser, sinon c'est la dernière envoyée.\n"
        "📤 Sortie en .mkv\n"
        "✖️ Tu peux tout annuler à tout moment : bouton « Annuler » ou /annuler\n\n"
        f"⌨️ <b>Commandes</b>\n{lines}")


@app.on_message(filters.command("menu") & owner)
async def cmd_menu(_, m):
    mid = await target_video(m)
    if not mid:
        return await m.reply_text("Envoie d'abord une vidéo 🎬")
    await m.reply_text(MENU_TEXT, reply_markup=menu(mid))


@app.on_message(filters.command("compresser") & owner)
async def cmd_compress(_, m):
    mid = await target_video(m)
    if not mid:
        return await m.reply_text("Envoie d'abord une vidéo 🎬")
    await m.reply_text("🗜 <b>Quelle qualité ?</b>", reply_markup=KB([
        [B("360p", f"c360:{mid}"), B("480p", f"c480:{mid}"), B("720p", f"c720:{mid}")],
        [B("✖️ Fermer", f"close:{mid}")]]))


@app.on_message(filters.command(list(CMD_ACTION)) & owner)
async def cmd_action(c, m):
    action = CMD_ACTION[m.command[0].lower()]
    mid = await target_video(m)
    if not mid:
        return await m.reply_text("Envoie d'abord une vidéo 🎬 (ou réponds à une vidéo avec la commande).")
    if action in PROMPTS:
        await set_pending(m.from_user.id, m.chat.id, mid, action)
        await m.reply_text(PROMPTS[action], reply_markup=abort_kb(mid))
    else:
        await m.reply_text("🚀 <b>C'est parti !</b>")
        asyncio.create_task(dispatch(c, m.chat.id, mid, action))


@app.on_message(filters.command("annuler") & owner)
async def cmd_cancel(_, m):
    n = 0
    res = await pool.execute("DELETE FROM pending WHERE user_id=$1", m.from_user.id)
    n += int(res.split()[-1])
    for (cid, sid), t in list(LOCAL.items()):
        if cid == m.chat.id and not t.done():
            t.cancel()
            n += 1
    rows = await pool.fetch("SELECT status_msg_id FROM heavy_jobs WHERE chat_id=$1 "
                            "AND status IN ('queued','running')", m.chat.id)
    for r in rows:
        if await cancel_heavy(m.chat.id, r["status_msg_id"]):
            n += 1
    await m.reply_text(f"🚫 <b>{n} élément(s) annulé(s)</b>" if n else "Rien à annuler 🙂")


@app.on_message(filters.command("historique") & owner)
async def cmd_history(_, m):
    rows = await pool.fetch("SELECT action,in_size,out_size,status,created_at FROM jobs "
                            "ORDER BY id DESC LIMIT 10")
    if not rows:
        return await m.reply_text("Aucun traitement pour l'instant.")
    icons = {"ok": "✅", "cancelled": "🚫"}
    lines = [f"{icons.get(r['status'], '❌')} <code>{r['action']}</code> · "
             f"{r['in_size'] / 1e6:.0f}→{r['out_size'] / 1e6:.0f} Mo · "
             f"{r['created_at']:%d/%m %H:%M}" for r in rows]
    await m.reply_text(f"🕘 <b>Derniers traitements</b>\n{LINE}\n" + "\n".join(lines))


@app.on_message(owner & is_video)
async def on_video(_, m):
    await pool.execute(
        """INSERT INTO last_video(user_id,chat_id,msg_id) VALUES($1,$2,$3)
           ON CONFLICT (user_id) DO UPDATE SET chat_id=$2,msg_id=$3""",
        m.from_user.id, m.chat.id, m.id)
    prewake()
    await m.reply_text(f"🎬 <b>Vidéo reçue !</b>\n{describe(m)}\n{LINE}\n{MENU_TEXT}",
                       reply_markup=menu(m.id), quote=True)


@app.on_callback_query(filters.user(OWNER_ID))
async def on_cb(c, q):
    action, _, arg = q.data.partition(":")
    chat_id = q.message.chat.id

    if action == "cancel":                    # ✖️ Annuler pendant une tâche
        ok = await cancel_status(chat_id, int(arg))
        return await q.answer("🚫 Annulation en cours…" if ok else "Cette tâche est déjà terminée.")

    if action == "close":                     # ✖️ Fermer un menu
        await q.answer()
        try:
            return await q.message.delete()
        except Exception:
            return

    if action == "abort":                     # ✖️ Annuler l'attente d'un fichier
        res = await pool.execute("DELETE FROM pending WHERE user_id=$1", q.from_user.id)
        if res.endswith(" 0"):
            await q.answer("Déjà pris en charge.")
            return await safe_edit(q.message, "✅ <i>Fichier déjà reçu.</i>")
        await q.answer("Annulé")
        return await safe_edit(q.message, "🚫 <b>Annulé</b>\n<i>Relance avec /menu quand tu veux.</i>")

    mid = int(arg)
    if action in PROMPTS:
        await set_pending(q.from_user.id, chat_id, mid, action)
        await q.message.edit_text(PROMPTS[action], reply_markup=abort_kb(mid))
    else:
        await q.message.edit_text("🚀 <b>C'est parti !</b>")
        asyncio.create_task(dispatch(c, chat_id, mid, action))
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
    asyncio.create_task(dispatch(c, row["chat_id"], row["msg_id"], row["action"], (m, ext.lower())))


@app.on_message(filters.private, group=-1)
async def debug_log(_, m):
    uid = m.from_user.id if m.from_user else None
    log.info("Message reçu de user_id=%s (OWNER_ID attendu=%s)", uid, OWNER_ID)


async def health(_):
    return web.Response(text="ok")


async def keepalive():
    """Render (offre gratuite) endort le service après 15 min sans requête HTTP entrante.
    Les messages Telegram n'en font pas partie : on s'appelle soi-même toutes les 4 min."""
    if not (SELF_URL and KEEPALIVE):
        log.info("Keepalive désactivé (RENDER_EXTERNAL_URL vide ou KEEPALIVE=0)")
        return
    log.info("Keepalive actif : ping de %s/health toutes les 4 min", SELF_URL)
    async with aiohttp.ClientSession() as s:
        while True:
            await asyncio.sleep(240)
            try:
                async with s.get(f"{SELF_URL}/health", timeout=aiohttp.ClientTimeout(total=20)) as r:
                    await r.read()
            except Exception as e:
                log.warning("Keepalive : %s", e)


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

    await pool.execute(HEAVY_DDL)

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
    ka = asyncio.create_task(keepalive())
    await idle()
    ka.cancel()
    await app.stop()


if __name__ == "__main__":
    loop.run_until_complete(main())
