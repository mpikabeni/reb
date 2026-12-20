import asyncio
import os
import time
from pathlib import Path

BASE = ["-map_metadata", "0", "-threads", "0"]

# Réglages d'encodage, modifiables via les variables d'environnement Render :
X264_PRESET = os.getenv("X264_PRESET", "ultrafast")          # ultrafast = le plus rapide
COMPRESS_CRF = os.getenv("COMPRESS_CRF", "31")               # plus haut = fichier plus petit
BURN_MAX_HEIGHT = int(os.getenv("BURN_MAX_HEIGHT", "720"))   # sous-titres incrustés : 0 = taille d'origine
BURN_CRF = os.getenv("BURN_CRF", "27")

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


async def run_ffmpeg(tmp: Path, args: list[str]):
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", *args,
        cwd=tmp, stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(err.decode(errors="ignore")[-700:])
