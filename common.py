import asyncio
import hashlib
import html
import inspect
import logging
import os
import time
from pathlib import Path

from pyrogram.enums import ParseMode
from pyrogram.file_id import FileId
from pyrogram.types import InlineKeyboardButton as B, InlineKeyboardMarkup as KB

log = logging.getLogger("common")

BASE = ["-map_metadata", "0", "-threads", "0"]

# Réglages d'encodage, modifiables via les variables d'environnement Render :
X264_PRESET = os.getenv("X264_PRESET", "ultrafast")          # ultrafast = le plus rapide
COMPRESS_CRF = os.getenv("COMPRESS_CRF", "31")               # plus haut = fichier plus petit
BURN_MAX_HEIGHT = int(os.getenv("BURN_MAX_HEIGHT", "720"))   # sous-titres incrustés : 0 = taille d'origine
BURN_CRF = os.getenv("BURN_CRF", "27")
DL_PARTS = int(os.getenv("DL_PARTS", "4"))                   # connexions parallèles pour télécharger (1 = désactivé)

HEAVY_DDL = """CREATE TABLE IF NOT EXISTS heavy_jobs(
    id SERIAL PRIMARY KEY, chat_id BIGINT, access_hash BIGINT, video_msg_id INT,
    extra_msg_id INT, extra_ext TEXT, action TEXT, status TEXT DEFAULT 'queued',
    status_msg_id INT, attempts INT DEFAULT 0, error TEXT,
    created_at TIMESTAMPTZ DEFAULT now(), started_at TIMESTAMPTZ)"""


def is_heavy(action: str) -> bool:
    """Actions qui réencodent la vidéo : confiées au serveur d'encodage."""
    return (action.startswith("c") and action[1:].isdigit()) or action == "subhard"


def build_args(action: str, ext: str) -> list[str]:
    # Sortie toujours en .mkv : garde les sous-titres, toutes les pistes, copie ultra rapide
    if action.startswith("c") and action[1:].isdigit():
        h = int(action[1:])
        return ["-i", "in.mkv", "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?", *BASE,
                "-vf", f"scale=-2:'min({h},ih)':flags=fast_bilinear", "-pix_fmt", "yuv420p",
                "-c:v", "libx264", "-preset", X264_PRESET, "-crf", COMPRESS_CRF,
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
    if action == "subhard":      # réencodage obligatoire (réduit à BURN_MAX_HEIGHT pour aller plus vite)
        scale = (f"scale=-2:'min({BURN_MAX_HEIGHT},ih)':flags=fast_bilinear,"
                 if BURN_MAX_HEIGHT > 0 else "")
        return ["-i", "in.mkv", "-vf", f"{scale}subtitles=extra{ext}", "-map", "0:v:0", "-map", "0:a?",
                *BASE, "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", X264_PRESET,
                "-crf", BURN_CRF, "-c:a", "copy", "out.mkv"]
    raise ValueError(action)


# ───────────────────────── Décoration & animations ─────────────────────────

esc = html.escape
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"          # spinner animé
LINE = "━" * 18                  # séparateur
TICK = 2.5                       # secondes entre deux rafraîchissements du message

TITLES = {"noaudio": "🔇 Retrait de l'audio", "nosub": "🚫 Retrait des sous-titres",
          "addaudio": "🔊 Ajout d'une piste audio", "subsoft": "💬 Ajout de sous-titres",
          "subhard": "🔥 Sous-titres incrustés", "extsub": "📄 Extraction des sous-titres"}


def title_of(action: str) -> str:
    if action.startswith("c") and action[1:].isdigit():
        return f"🗜 Compression {action[1:]}p"
    return TITLES.get(action, "🎬 Traitement")


def steps_for(action: str) -> list[tuple[str, str]]:
    if action == "extsub":
        work = ("📄", "Extraction")
    elif is_heavy(action):
        work = ("🗜", "Réencodage")
    else:
        work = ("⚙️", "Traitement")
    return [("⬇️", "Téléchargement"), work, ("⬆️", "Envoi")]


def fmt(sec: float) -> str:
    return f"{sec:.0f}s" if sec < 60 else f"{int(sec // 60)}min{int(sec % 60):02d}s"


def clock(sec: float) -> str:
    sec = int(max(sec, 0))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def bar(pct: float, width: int = 12) -> str:
    n = round(width * max(0.0, min(pct, 100.0)) / 100)
    return "▰" * n + "▱" * (width - n)


def cancel_kb(status_id: int) -> KB:
    return KB([[B("✖️ Annuler", f"cancel:{status_id}")]])


def cancel_key(token: str) -> str:
    """Secret partagé bot ↔ encodeur (dérivé de BOT_TOKEN, rien de plus à configurer)."""
    return hashlib.sha256(f"cancel|{token}".encode()).hexdigest()[:24]


async def safe_edit(msg, text: str, kb=None):
    """Édite un message sans jamais lever d'erreur (flood, message identique, supprimé…).
    Sans `kb`, le clavier du message disparaît."""
    try:
        await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        pass


class Status:
    """Message d'état animé : étapes ✅/🔄/▫️, barre de progression, vitesse, temps restant,
    spinner et bouton « Annuler ». Un petit minuteur le rafraîchit toutes les TICK secondes ;
    les callbacks de progression ne font que mettre à jour des chiffres (pas d'appel réseau)."""

    def __init__(self, msg, title: str, steps: list[tuple[str, str]]):
        self.msg, self.title, self.steps = msg, title, steps
        self.idx = 0
        self.note = ""
        self.cur = self.total = 0
        self._ratio = None
        self.frame = 0
        self.times: dict[int, float] = {}
        self.t_start = self.t_step = time.monotonic()
        self.kb = cancel_kb(msg.id)
        self.closed = False
        self._task = None

    # --- mises à jour d'état (sans réseau) ---
    async def cb(self, cur, total):          # à passer en `progress=` à Pyrogram
        self.cur, self.total = cur, total

    def set_ratio(self, r: float):           # progression ffmpeg (0..1)
        self._ratio = max(0.0, min(r, 1.0))

    @property
    def ratio(self):
        if self._ratio is not None:
            return self._ratio
        return self.cur / self.total if self.total else None

    # --- affichage ---
    def _detail(self, now: float) -> list[str]:
        el = now - self.t_step
        r = self.ratio
        lines = []
        if r is not None:
            lines.append(f"↳ <code>{bar(r * 100)} {r * 100:3.0f}%</code>")
            bits = []
            if self.total:
                bits.append(f"📦 {self.cur / 1e6:.0f}/{self.total / 1e6:.0f} Mo")
                if el >= 2:
                    bits.append(f"🚀 {self.cur / el / 1e6:.1f} Mo/s")
            if 0.02 < r < 1 and el >= 3:
                bits.append(f"⏳ reste ≈ {clock(el * (1 - r) / r)}")
            if bits:
                lines.append("↳ " + " · ".join(bits))
        else:
            lines.append(f"↳ ⏱ {clock(el)}")
        if self.note:
            lines.append(f"↳ 💡 <i>{esc(self.note)}</i>")
        return lines

    def render(self) -> str:
        now = time.monotonic()
        spin = SPIN[self.frame % len(SPIN)]
        out = [f"<b>{esc(self.title)}</b>", LINE]
        for i, (icon, label) in enumerate(self.steps):
            if i < self.idx:
                out.append(f"✅ {label} · {fmt(self.times.get(i, 0))}")
            elif i == self.idx:
                out.append(f"{icon} <b>{label}</b> {spin}")
                out += self._detail(now)
            else:
                out.append(f"▫️ {label}")
        out.append(f"\n🕒 Total : {clock(now - self.t_start)}")
        return "\n".join(out)

    async def refresh(self):
        if self.closed:
            return
        self.frame += 1
        await safe_edit(self.msg, self.render(), self.kb)

    async def step(self, idx: int, note: str = ""):
        now = time.monotonic()
        if idx != self.idx:
            self.times[self.idx] = now - self.t_step
            self.idx = idx
        self.t_step = now
        self.note, self.cur, self.total, self._ratio = note, 0, 0, None
        await self.refresh()

    async def start(self):
        await self.refresh()

        async def tick():
            while True:
                await asyncio.sleep(TICK)
                await self.refresh()
        self._task = asyncio.create_task(tick())

    def stop(self):
        self.closed = True
        if self._task:
            self._task.cancel()
            self._task = None

    async def finish(self, text: str):
        """Fige le message avec un texte final (et retire le bouton Annuler)."""
        self.stop()
        await safe_edit(self.msg, text, None)

    async def delete(self):
        self.stop()
        try:
            await self.msg.delete()
        except Exception:
            pass


def summary(in_size, out_size, t_dl, t_work, t_up=None, icon="⚙️") -> str:
    delta = (out_size / in_size - 1) * 100 if in_size else 0
    up = f" · ⬆️ {fmt(t_up)}" if t_up is not None else ""
    return (f"✅ <b>Terminé !</b>\n"
            f"📦 {in_size / 1e6:.1f} Mo ➜ {out_size / 1e6:.1f} Mo ({delta:+.0f}%)\n"
            f"⬇️ {fmt(t_dl)} · {icon} {fmt(t_work)}{up}")


# ───────────────────────────── Fichiers & ffmpeg ─────────────────────────────

def new_loop():
    """Boucle asyncio : uvloop si disponible (nettement plus rapide), sinon asyncio standard."""
    try:
        import uvloop
        return uvloop.new_event_loop()
    except ImportError:
        return asyncio.new_event_loop()


CHUNK = 1024 * 1024          # taille d'un bloc GetFile de Telegram
MIN_PARALLEL = 8 * CHUNK     # en dessous, un téléchargement normal suffit


async def _parallel_download(c, media, dest: Path, size: int, progress, parts: int):
    """Pyrogram télécharge par défaut un seul bloc de 1 Mo à la fois (une seule connexion).
    Ici le fichier est découpé en `parts` tranches téléchargées en même temps, chacune sur sa
    propre connexion, et écrites à leur place dans le fichier."""
    fid = FileId.decode(media.file_id)
    total_chunks = -(-size // CHUNK)
    per = -(-total_chunks // min(parts, total_chunks))
    ranges = [(i, min(per, total_chunks - i)) for i in range(0, total_chunks, per)]
    done = 0
    with open(dest, "wb") as f:
        f.truncate(size)

    async def part(start: int, n: int):
        nonlocal done
        with open(dest, "r+b") as f:
            f.seek(start * CHUNK)
            async for chunk in c.get_file(fid, size, limit=n, offset=start):
                f.write(chunk)
                done += len(chunk)
                if progress:
                    r = progress(min(done, size), size)
                    if inspect.isawaitable(r):
                        await r

    await asyncio.gather(*(part(s, n) for s, n in ranges))
    if done != size:
        raise RuntimeError(f"téléchargement incomplet ({done}/{size} octets)")


async def fetch(c, msg, dest: Path, progress=None, parts: int = DL_PARTS):
    """Télécharge le média d'un message vers `dest`, en parallèle si le fichier est gros.
    En cas de souci avec le mode parallèle, on retombe sur le téléchargement normal."""
    media = getattr(msg, msg.media.value, None) if msg.media else None
    size = getattr(media, "file_size", 0) or 0
    if media is not None and parts > 1 and size >= MIN_PARALLEL:
        try:
            await _parallel_download(c, media, dest, size, progress, parts)
            return
        except Exception as e:      # l'annulation (CancelledError) n'est pas attrapée ici
            log.warning("Téléchargement parallèle impossible (%s), mode normal", e)
            dest.unlink(missing_ok=True)
    path = Path(await c.download_media(msg, file_name=str(dest), progress=progress))
    if path != dest:
        path.rename(dest)


async def probe_duration(tmp: Path, name: str = "in.mkv") -> float:
    """Durée de la vidéo en secondes (0 si inconnue) : sert à calculer le % d'avancement."""
    try:
        p = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=nw=1:nk=1", name, cwd=tmp,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await p.communicate()
        return float(out.decode().strip())
    except Exception:
        return 0.0


async def run_ffmpeg(tmp: Path, args: list[str], on_progress=None, duration: float = 0.0):
    """Lance ffmpeg. `on_progress(ratio)` est appelé avec l'avancement (0..1) si la durée est connue.
    Si la tâche est annulée, ffmpeg est tué proprement."""
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
        "-progress", "pipe:1", "-nostats", *args,
        cwd=tmp, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    err_task = asyncio.create_task(proc.stderr.read())
    try:
        async for raw in proc.stdout:
            line = raw.decode(errors="ignore").strip()
            if on_progress and duration > 0 and line.startswith(("out_time_us=", "out_time_ms=")):
                try:
                    on_progress(int(line.split("=", 1)[1]) / 1e6 / duration)
                except ValueError:
                    pass
        await proc.wait()
        err = await err_task
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        err_task.cancel()
        raise
    if proc.returncode != 0:
        raise RuntimeError(err.decode(errors="ignore")[-700:])
