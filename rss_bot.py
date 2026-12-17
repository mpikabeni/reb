#!/usr/bin/env python3
"""
Bot Telegram privé : planning anime/manga (base interne SQLite) + flux RSS.

Planning (heure de Brazzaville, UTC+1) :
  /planning [jour|date]   planning interactif (boutons, pages, jours de la semaine)
  /semaine                résumé des 7 prochains jours
  /nouveautes             séries dont la 1re diffusion est à venir
  /catalogue              liste des séries enregistrées
  /ajouter ...            ajoute une série (voir /ajouter sans argument)
  /supprimer <id>         supprime une série

Flux RSS :
  /add <url>   /remove <url>   /list

Variables d'environnement :
  TELEGRAM_TOKEN, TELEGRAM_CHAT_ID   (obligatoires)
  CHECK_INTERVAL   secondes entre deux vérifications RSS (défaut 300)
  TIMEZONE         défaut Africa/Brazzaville
  ANILIST          1 (défaut) = planning automatique depuis AniList, 0 = désactivé
  MIN_POPULARITY   seuil de popularité AniList (défaut 5000)
  SYNC_HOURS       heures entre deux synchros (défaut 6)
  DATA_DIR         dossier de la base (défaut : dossier du script)

Lancement :
  pip install feedparser requests tzdata
  python rss_bot.py
"""

import html
import json
import os
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests
from http.server import BaseHTTPRequestHandler, HTTPServer

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
INTERVAL = int(os.environ.get("CHECK_INTERVAL", "300"))

TZ_NAME = os.environ.get("TIMEZONE", "Africa/Brazzaville")
try:
    TZ = ZoneInfo(TZ_NAME)
except Exception:  # Windows sans le paquet tzdata : Brazzaville = UTC+1 toute l'année
    TZ = timezone(timedelta(hours=1))
TZ_CITY = TZ_NAME.split("/")[-1].replace("_", " ")

# DATA_DIR : dossier où sont gardés bot.db, feeds.txt et seen.json
# (sur Render : le point de montage du disque persistant, ex. /data)
BASE_DIR = Path(os.environ.get("DATA_DIR") or Path(__file__).parent)
try:
    BASE_DIR.mkdir(parents=True, exist_ok=True)
except OSError:  # dossier inaccessible (ex. DATA_DIR sans disque) : on reste dans le projet
    print(f"[!] DATA_DIR={BASE_DIR} inaccessible, utilisation du dossier du bot.")
    BASE_DIR = Path(__file__).parent
DB_FILE = BASE_DIR / "bot.db"
FEEDS_FILE = BASE_DIR / "feeds.txt"
SEEN_FILE = BASE_DIR / "seen.json"
API = f"https://api.telegram.org/bot{TOKEN}"

ANILIST_ON = os.environ.get("ANILIST", "1") != "0"          # synchro automatique du planning
MIN_POPULARITY = int(os.environ.get("MIN_POPULARITY", "5000"))  # filtre les séries peu connues
SYNC_EVERY = int(os.environ.get("SYNC_HOURS", "6")) * 3600
ANILIST_URL = "https://graphql.anilist.co"

JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
        "août", "septembre", "octobre", "novembre", "décembre"]
LANG_FLAGS = {"fr": "🇫🇷", "intl": "🌐"}
LANG_NAMES = {"fr": "VF 🇫🇷", "intl": "VOSTFR 🌐"}
LANG_ALIASES = {"fr": "fr", "vf": "fr", "intl": "intl", "int": "intl", "vostfr": "intl", "vo": "intl"}
PAGE_SIZE = 5


# ---------- Heure ----------

def now():
    return datetime.now(TZ)


def today():
    return now().date()


def tz_label():
    hours = (now().utcoffset() or timedelta(0)).total_seconds() / 3600
    sign = "+" if hours >= 0 else "-"
    hours = abs(hours)
    txt = str(int(hours)) if hours == int(hours) else f"{hours:.1f}"
    return f"{TZ_CITY} (UTC{sign}{txt})"


def fmt_time(hhmm):
    return hhmm.replace(":", "h")


def fmt_date(d):
    return f"{d.day} {MOIS[d.month - 1]} {d.year}"


# ---------- Base de données interne (SQLite) ----------

def _connect():
    con = sqlite3.connect(DB_FILE)
    con.row_factory = sqlite3.Row
    return con


def rows(sql, args=()):
    con = _connect()
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def execute(sql, args=()):
    con = _connect()
    try:
        with con:
            cur = con.execute(sql, args)
            return cur.lastrowid, cur.rowcount
    finally:
        con.close()


def init_db():
    execute("""
        CREATE TABLE IF NOT EXISTS series (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            kind          TEXT    NOT NULL,   -- anime | manga
            title         TEXT    NOT NULL,
            start_date    TEXT    NOT NULL,   -- date ISO de la 1re diffusion enregistrée
            air_time      TEXT    NOT NULL,   -- HH:MM, heure locale du bot
            season        INTEGER NOT NULL,
            start_episode INTEGER NOT NULL,   -- épisode diffusé à start_date
            total         INTEGER,            -- nombre total d'épisodes (optionnel)
            langs         TEXT    NOT NULL    -- fr, intl ou fr,intl
        )""")


SEED_FILE = Path(__file__).parent / "series.json"


def seed_db():
    """Base vide (ex. redémarrage sur Render) : recharge les séries depuis series.json du projet."""
    if not SEED_FILE.exists() or rows("SELECT COUNT(*) AS c FROM series")[0]["c"]:
        return
    for it in json.loads(SEED_FILE.read_text(encoding="utf-8")):
        execute(
            "INSERT INTO series (kind, title, start_date, air_time, season, start_episode, total, langs) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (it["kind"], it["title"], it["start_date"], it.get("air_time", "00:00"),
             it.get("season", 1), it.get("start_episode", 1), it.get("total"), it.get("langs", "intl")),
        )
    print("Séries rechargées depuis series.json")


def export_text():
    r = rows("SELECT kind,title,start_date,air_time,season,start_episode,total,langs FROM series ORDER BY id")
    data = [dict(x) for x in r]
    return ("<b>📦 Sauvegarde</b>\nCopie ce texte dans <code>series.json</code> de ton projet "
            "(GitHub) pour que les séries survivent à un redémarrage :\n\n"
            f"<pre>{html.escape(json.dumps(data, ensure_ascii=False, indent=1))}</pre>")


def init_airing():
    execute("""
        CREATE TABLE IF NOT EXISTS airing (
            media_id   INTEGER NOT NULL,
            episode    INTEGER NOT NULL,
            air_ts     INTEGER NOT NULL,   -- timestamp UTC
            title      TEXT    NOT NULL,
            popularity INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (media_id, episode)
        )""")


AIRING_QUERY = """
query ($from: Int, $to: Int, $page: Int) {
  Page(page: $page, perPage: 50) {
    pageInfo { hasNextPage }
    airingSchedules(airingAt_greater: $from, airingAt_lesser: $to, sort: TIME) {
      airingAt episode
      media { id format countryOfOrigin isAdult popularity title { romaji english } }
    }
  }
}"""


def sync_anilist(days=8):
    """Télécharge les sorties des prochains jours depuis AniList. Retourne le nombre gardé."""
    start = int(datetime.combine(today(), datetime.min.time(), TZ).timestamp())
    end = start + days * 86400
    items, page = [], 1
    while page <= 8:
        r = requests.post(ANILIST_URL, timeout=20, json={
            "query": AIRING_QUERY, "variables": {"from": start - 1, "to": end, "page": page}})
        r.raise_for_status()
        data = r.json()["data"]["Page"]
        items += data["airingSchedules"]
        if not data["pageInfo"]["hasNextPage"]:
            break
        page += 1
        time.sleep(2)

    keep = []
    for it in items:
        m = it["media"]
        if (m["format"] in ("TV", "TV_SHORT", "ONA") and m["countryOfOrigin"] == "JP"
                and not m["isAdult"] and (m["popularity"] or 0) >= MIN_POPULARITY):
            title = m["title"].get("english") or m["title"].get("romaji") or "?"
            keep.append((m["id"], it["episode"], it["airingAt"], title, m["popularity"] or 0))

    con = _connect()
    try:
        with con:
            con.execute("DELETE FROM airing WHERE air_ts >= ?", (start,))
            con.executemany("INSERT OR REPLACE INTO airing VALUES (?, ?, ?, ?, ?)", keep)
    finally:
        con.close()
    return len(keep)


def api_releases_on(d):
    a = datetime.combine(d, datetime.min.time(), TZ)
    return rows("SELECT * FROM airing WHERE air_ts >= ? AND air_ts < ? ORDER BY air_ts, title",
                (int(a.timestamp()), int((a + timedelta(days=1)).timestamp())))


def episode_on(s, d):
    """Diffusion hebdomadaire : retourne le numéro d'épisode diffusé le jour d, ou None."""
    delta = (d - date.fromisoformat(s["start_date"])).days
    if delta < 0 or delta % 7:
        return None
    ep = s["start_episode"] + delta // 7
    if s["total"] and ep > s["total"]:
        return None
    return ep


def releases_on(d):
    out = []
    for s in rows("SELECT * FROM series ORDER BY air_time, title"):
        ep = episode_on(s, d)
        if ep is not None:
            out.append((s, ep))
    return out


def flags(langs):
    return "".join(LANG_FLAGS[l] for l in langs.split(",") if l in LANG_FLAGS)


# ---------- Telegram ----------

def strip_styles(payload):
    for row in payload.get("reply_markup", {}).get("inline_keyboard", []):
        for btn in row:
            btn.pop("style", None)


def tg(method, payload):
    for _ in range(3):
        r = requests.post(f"{API}/{method}", json=payload, timeout=20)
        if r.status_code == 429:  # limite de débit
            time.sleep(r.json().get("parameters", {}).get("retry_after", 5) + 1)
            continue
        if r.status_code == 400 and "style" in r.text.lower() and "reply_markup" in payload:
            strip_styles(payload)  # client/serveur sans couleurs de boutons : on réessaie sans
            continue
        r.raise_for_status()
        return r.json().get("result")
    raise RuntimeError(f"Échec de {method}")


def send_message(text, preview=True):
    return tg("sendMessage", {
        "chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
        "disable_web_page_preview": not preview,
    })


def send_long(text, preview=False):
    """Découpe par lignes pour rester sous la limite de 4096 caractères."""
    chunk = ""
    for line in text.split("\n"):
        if len(chunk) + len(line) + 1 > 3800:
            send_message(chunk, preview)
            chunk = ""
        chunk += ("\n" if chunk else "") + line
    if chunk:
        send_message(chunk, preview)


def send_item(item):
    if isinstance(item, tuple):  # (texte, clavier)
        text, kb = item
        tg("sendMessage", {
            "chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True, "reply_markup": kb,
        })
    else:
        send_long(item)


def get_updates(offset, timeout=30):
    r = requests.get(
        f"{API}/getUpdates",
        params={"offset": offset, "timeout": timeout,
                "allowed_updates": json.dumps(["message", "callback_query"])},
        timeout=timeout + 10,
    )
    r.raise_for_status()
    return r.json().get("result", [])


def register_commands():
    cmds = [
        {"command": "planning", "description": "Planning du jour (boutons)"},
        {"command": "semaine", "description": "Résumé des 7 prochains jours"},
        {"command": "nouveautes", "description": "Prochaines sorties"},
        {"command": "catalogue", "description": "Séries enregistrées"},
        {"command": "sync", "description": "Mettre à jour le planning (AniList)"},
        {"command": "export", "description": "Sauvegarder les séries (series.json)"},
        {"command": "ajouter", "description": "Ajouter une série"},
        {"command": "supprimer", "description": "Supprimer une série"},
        {"command": "add", "description": "Ajouter un flux RSS"},
        {"command": "remove", "description": "Retirer un flux RSS"},
        {"command": "list", "description": "Lister les flux RSS"},
    ]
    try:
        requests.post(f"{API}/setMyCommands", json={"commands": cmds}, timeout=15)
    except requests.RequestException:
        pass


# ---------- Affichage du planning ----------

def day_view(d, page=0):
    """Retourne (texte, clavier). Avec page=None : texte complet sans boutons."""
    rel = releases_on(d)
    # Une entrée par langue (VF 🇫🇷 puis VOSTFR 🌐), comme sur le bot Crunchyroll
    animes = []
    for s, e in rel:
        if s["kind"] != "anime":
            continue
        for lg in s["langs"].split(","):
            if lg in LANG_FLAGS:
                animes.append({"time": s["air_time"], "title": s["title"], "season": s["season"],
                               "ep": e, "lang": lg, "cb": f"dt:{s['id']}:{e}"})
    known = {x["title"].lower() for x in animes}
    for a in api_releases_on(d):  # sorties venant d'AniList (VOSTFR par défaut)
        if a["title"].lower() in known:
            continue
        animes.append({"time": datetime.fromtimestamp(a["air_ts"], TZ).strftime("%H:%M"),
                       "title": a["title"], "season": None, "ep": a["episode"], "lang": "intl",
                       "cb": f"da:{a['media_id']}:{a['episode']}"})
    animes.sort(key=lambda x: (x["time"], x["title"].lower(), x["lang"] != "fr"))
    mangas = [(s, e) for s, e in rel if s["kind"] == "manga"]

    if page is None:
        pages, page, chunk = 1, 0, animes
    else:
        pages = max(1, -(-len(animes) // PAGE_SIZE))
        page = min(max(page, 0), pages - 1)
        chunk = animes[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]

    t = today()
    suffix = " · Aujourd'hui" if d == t else (" · Demain" if d == t + timedelta(days=1) else "")
    lines = [f"<b>📅 {JOURS[d.weekday()].capitalize()} {d.day} {MOIS[d.month - 1]}</b>{suffix}",
             f"🌍 <i>Heure de {tz_label()}</i>", ""]

    for x in chunk:
        saison = f"Saison {x['season']} · " if x["season"] else ""
        lines.append(f"🕐 <b>{fmt_time(x['time'])}</b> : {html.escape(x['title'])}  "
                     f"{saison}Épisode {x['ep']} {LANG_FLAGS[x['lang']]}")
        lines.append("")
    if page == pages - 1:
        for s, e in mangas:
            lines.append(f"📖 <b>{html.escape(s['title'])}</b> · Chapitre {e}")
            lines.append("")
    if not animes and not mangas:
        lines.append("😴 Aucune sortie prévue ce jour-là.")
    text = "\n".join(lines).strip()

    kb = []
    # Un bouton par entrée : bleu = VF, vert = VOSTFR
    for x in chunk:
        label = f"🕐{fmt_time(x['time'])} {x['title']} {LANG_FLAGS[x['lang']]}"
        if len(label) > 40:
            label = label[:39] + "…"
        style = "primary" if x["lang"] == "fr" else "success"
        kb.append([{"text": label, "callback_data": x["cb"], "style": style}])

    # Pagination
    if pages > 1:
        row = []
        if page > 0:
            row.append({"text": "◀️", "callback_data": f"pl:{d:%Y%m%d}:{page - 1}"})
        row.append({"text": f"{page + 1}/{pages}", "callback_data": "nop"})
        if page < pages - 1:
            row.append({"text": "▶️", "callback_data": f"pl:{d:%Y%m%d}:{page + 1}"})
        kb.append(row)

    # Les 7 jours de la semaine
    monday = d - timedelta(days=d.weekday())
    week = []
    for i in range(7):
        day = monday + timedelta(days=i)
        ab = JOURS[i][:2].capitalize()
        week.append({"text": f"•{ab}•" if day == d else ab, "callback_data": f"pl:{day:%Y%m%d}:0"})
    kb.append(week)
    kb.append([
        {"text": "⏪ Semaine préc.", "callback_data": f"pl:{d - timedelta(days=7):%Y%m%d}:0"},
        {"text": "Semaine suiv. ⏩", "callback_data": f"pl:{d + timedelta(days=7):%Y%m%d}:0"},
    ])

    last = []
    if d != t:
        last.append({"text": "📅 Aujourd'hui", "callback_data": f"pl:{t:%Y%m%d}:0"})
    last.append({"text": "✖️ Fermer", "callback_data": "x", "style": "danger"})
    kb.append(last)
    return text, {"inline_keyboard": kb}


def detail_text(sid, ep):
    r = rows("SELECT * FROM series WHERE id=?", (sid,))
    if not r:
        return "Série introuvable (supprimée ?)."
    s = r[0]
    noun = "Épisode" if s["kind"] == "anime" else "Chapitre"
    sd = date.fromisoformat(s["start_date"])
    langs = " · ".join(LANG_NAMES[l] for l in s["langs"].split(",") if l in LANG_NAMES)
    lines = [s["title"], f"Saison {s['season']} · {noun} {ep}"]
    if s["total"]:
        lines.append(f"{s['total']} épisodes au total")
    lines.append(f"Diffusion : {JOURS[sd.weekday()]} à {fmt_time(s['air_time'])}")
    lines.append(f"Langues : {langs}")
    return "\n".join(lines)[:200]


def detail_api(mid, ep):
    r = rows("SELECT * FROM airing WHERE media_id=? AND episode=?", (mid, ep))
    if not r:
        return "Sortie introuvable (planning mis à jour ?)."
    a = r[0]
    dt = datetime.fromtimestamp(a["air_ts"], TZ)
    return (f"{a['title']}\nÉpisode {ep}\n"
            f"Diffusion : {JOURS[dt.weekday()]} {dt.day} {MOIS[dt.month - 1]} à {fmt_time(dt.strftime('%H:%M'))}\n"
            f"({tz_label()})\nSource : AniList")[:200]


def week_texts():
    t = today()
    return [day_view(t + timedelta(days=i), None)[0] for i in range(7)]


def catalogue_text():
    r = rows("SELECT * FROM series ORDER BY kind, title")
    if not r:
        return "La base est vide. Ajoute des séries avec /ajouter."
    lines = ["<b>📚 Catalogue</b>"]
    for s in r:
        sd = date.fromisoformat(s["start_date"])
        icon = "🎬" if s["kind"] == "anime" else "📖"
        lines.append(f"#{s['id']} {icon} <b>{html.escape(s['title'])}</b> · {JOURS[sd.weekday()]} "
                     f"{fmt_time(s['air_time'])} · S{s['season']} · {flags(s['langs'])}")
    lines.append("\nSupprimer : /supprimer 3 (avec le numéro voulu)")
    return "\n".join(lines)


def nouveautes_text():
    r = rows("SELECT * FROM series WHERE start_date > ? ORDER BY start_date, air_time",
             (today().isoformat(),))
    if not r:
        return ("Aucune nouveauté enregistrée.\nAjoute-en avec /ajouter en indiquant la date "
                "de 1re diffusion (JJ/MM/AAAA).")
    lines = ["<b>🆕 Prochaines sorties</b>"]
    for s in r:
        icon = "🎬" if s["kind"] == "anime" else "📖"
        lines.append(f"• {fmt_date(date.fromisoformat(s['start_date']))} à {fmt_time(s['air_time'])} — "
                     f"{icon} <b>{html.escape(s['title'])}</b> (S{s['season']}) {flags(s['langs'])}")
    return "\n".join(lines)


# ---------- Ajout / suppression de séries ----------

ADD_USAGE = (
    "Format :\n"
    "<code>/ajouter type | titre | jour ou date | heure | saison | épisode | langues | total</code>\n\n"
    "Seuls les 4 premiers champs sont obligatoires.\n\n"
    "Exemples :\n"
    "<code>/ajouter anime | The Ramparts of Ice | jeudi | 17:05 | 2 | 12 | fr,intl</code>\n"
    "<code>/ajouter anime | Nouvel Anime | 15/01/2027 | 18:30 | 1 | 1 | intl | 12</code>\n"
    "<code>/ajouter manga | Reborn Rich | jeudi | - | 1 | 120</code>\n\n"
    "• type : anime ou manga\n"
    "• jour : lundi à dimanche (prochaine occurrence), ou une date JJ/MM/AAAA = 1re diffusion\n"
    "• épisode : numéro diffusé à cette première date\n"
    "• langues : fr, intl, ou fr,intl\n"
    f"• l'heure est en heure de {TZ_CITY}"
)


def parse_start(s):
    s = s.strip().lower()
    t = today()
    if s in JOURS:
        return t + timedelta(days=(JOURS.index(s) - t.weekday()) % 7)
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def parse_time(s):
    s = s.strip().lower()
    if s in ("", "-"):
        return "00:00"
    m = re.fullmatch(r"(\d{1,2})[:h](\d{2})?", s)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if h > 23 or mi > 59:
        return None
    return f"{h:02d}:{mi:02d}"


def parse_day(arg):
    a = arg.lower().strip()
    t = today()
    if a in ("", "aujourd'hui", "aujourdhui", "auj", "today"):
        return t
    if a in ("demain", "tomorrow"):
        return t + timedelta(days=1)
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})", a)
    if m:
        try:
            return date(t.year, int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    return parse_start(a)


def cmd_add_series(arg):
    f = [x.strip() for x in arg.split("|")]
    if len(f) < 4:
        return ADD_USAGE
    kind, title = f[0].lower(), f[1]
    start, at = parse_start(f[2]), parse_time(f[3])
    if kind not in ("anime", "manga") or not title or not start or not at:
        return ADD_USAGE

    def field(i):
        return f[i] if len(f) > i and f[i] not in ("", "-") else None

    try:
        season = int(field(4) or 1)
        episode = int(field(5) or 1)
        total = int(field(7)) if field(7) else None
    except ValueError:
        return ADD_USAGE

    langs = []
    for token in re.split(r"[,\s+/]+", (field(6) or "intl").lower()):
        key = LANG_ALIASES.get(token)
        if key and key not in langs:
            langs.append(key)
    langs = ",".join(langs or ["intl"])

    sid, _ = execute(
        "INSERT INTO series (kind, title, start_date, air_time, season, start_episode, total, langs) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (kind, title, start.isoformat(), at, season, episode, total, langs),
    )
    quand = "1re diffusion" if start > today() else "prochaine diffusion"
    return (f"✅ Ajouté (#{sid}) : <b>{html.escape(title)}</b>\n"
            f"{quand} : {JOURS[start.weekday()]} {fmt_date(start)} à {fmt_time(at)}, puis chaque semaine.")


# ---------- Flux RSS ----------

def load_feeds():
    if not FEEDS_FILE.exists():
        return []
    lines = FEEDS_FILE.read_text(encoding="utf-8").splitlines()
    return [l.strip() for l in lines if l.strip() and not l.startswith("#")]


def save_feeds(feeds):
    FEEDS_FILE.write_text("\n".join(feeds) + "\n", encoding="utf-8")


def load_seen():
    if SEEN_FILE.exists():
        try:
            return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {}


def save_seen(seen):
    SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False), encoding="utf-8")


def entry_id(entry):
    return entry.get("id") or entry.get("link") or entry.get("title")


def check_feed(feed_url, seen):
    parsed = feedparser.parse(feed_url)
    if parsed.bozo and not parsed.entries:
        print(f"[!] Flux illisible : {feed_url}")
        return

    feed_title = html.escape(parsed.feed.get("title", feed_url))
    known = set(seen.get(feed_url, []))
    first_run = feed_url not in seen
    new_entries = [e for e in parsed.entries if entry_id(e) not in known]

    # Premier passage : on mémorise l'existant sans rien envoyer (évite le flood)
    if not first_run:
        for entry in reversed(new_entries):  # du plus ancien au plus récent
            title = html.escape(entry.get("title", "Sans titre"))
            link = entry.get("link", "")
            send_message(f"<b>{feed_title}</b>\n{title}\n{link}")
            time.sleep(1)

    all_ids = [entry_id(e) for e in parsed.entries]
    seen[feed_url] = list(dict.fromkeys(all_ids + list(known)))[:500]


def check_all_feeds():
    feeds = load_feeds()
    seen = load_seen()
    for feed in feeds:
        try:
            check_feed(feed, seen)
        except Exception as exc:  # un flux en panne ne doit pas bloquer les autres
            print(f"[!] Erreur sur {feed} : {exc}")
    save_seen(seen)


# ---------- Commandes et boutons ----------

HELP = (
    "<b>Planning</b>\n"
    "/planning [jour] : planning interactif\n"
    "/semaine : résumé des 7 prochains jours\n"
    "/nouveautes : prochaines sorties\n"
    "/catalogue : séries enregistrées\n"
    "/ajouter : ajouter une série\n"
    "/supprimer 3 : supprimer la série n°3\n"
    "/sync : mise à jour du planning depuis AniList\n"
    "/export : sauvegarde des séries (series.json)\n\n"
    "<b>Flux RSS</b>\n"
    "/add url · /remove url · /list"
)


def handle_command(text):
    """Retourne un texte, un tuple (texte, clavier), une liste de ces éléments, ou None."""
    parts = text.strip().split(maxsplit=1)
    cmd = parts[0].lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd == "/planning":
        d = parse_day(arg)
        if d is None:
            return "Jour inconnu. Exemples : /planning, /planning demain, /planning vendredi, /planning 25/12"
        return day_view(d, 0)
    if cmd == "/semaine":
        return week_texts()
    if cmd == "/nouveautes":
        return nouveautes_text()
    if cmd == "/sync":
        try:
            return f"✅ Planning AniList mis à jour : {sync_anilist()} sorties sur 8 jours."
        except Exception as exc:
            return f"⚠️ Synchronisation impossible : {html.escape(str(exc))[:200]}"
    if cmd == "/export":
        return export_text()
    if cmd == "/catalogue":
        return catalogue_text()
    if cmd == "/ajouter":
        return cmd_add_series(arg) if arg else ADD_USAGE
    if cmd == "/supprimer":
        if not arg.isdigit():
            return "Usage : /supprimer 3 (numéro visible dans /catalogue)"
        _, count = execute("DELETE FROM series WHERE id=?", (int(arg),))
        return "🗑 Série supprimée." if count else "Numéro introuvable."

    feeds = load_feeds()

    if cmd == "/add":
        if not arg.startswith(("http://", "https://")):
            return "Usage : /add https://exemple.com/flux.xml"
        if arg in feeds:
            return "Ce flux est déjà dans la liste."
        parsed = feedparser.parse(arg)
        if parsed.bozo and not parsed.entries:
            return "Impossible de lire ce flux, vérifie l'URL."
        feeds.append(arg)
        save_feeds(feeds)
        titre = html.escape(parsed.feed.get("title", arg))
        return f"Flux ajouté : <b>{titre}</b>\nTu seras notifié des prochaines nouveautés."

    if cmd == "/remove":
        if arg not in feeds:
            return "Flux introuvable. Utilise /list pour voir la liste."
        feeds.remove(arg)
        save_feeds(feeds)
        return "Flux retiré."

    if cmd == "/list":
        if not feeds:
            return "Aucun flux pour l'instant. Ajoute-en avec /add suivi de l'adresse du flux."
        return "Flux suivis :\n" + "\n".join(f"{i}. {html.escape(f)}" for i, f in enumerate(feeds, 1))

    if cmd in ("/start", "/help"):
        return HELP

    return None


def handle_callback(cq):
    msg = cq.get("message") or {}
    answer = {"callback_query_id": cq["id"]}
    if str(msg.get("chat", {}).get("id")) == str(CHAT_ID):
        data = cq.get("data", "")
        try:
            if data.startswith("pl:"):
                _, ds, page = data.split(":")
                text, kb = day_view(datetime.strptime(ds, "%Y%m%d").date(), int(page))
                tg("editMessageText", {
                    "chat_id": CHAT_ID, "message_id": msg["message_id"], "text": text,
                    "parse_mode": "HTML", "disable_web_page_preview": True, "reply_markup": kb,
                })
            elif data.startswith("dt:"):
                _, sid, ep = data.split(":")
                answer.update(text=detail_text(int(sid), int(ep)), show_alert=True)
            elif data.startswith("da:"):
                _, mid, ep = data.split(":")
                answer.update(text=detail_api(int(mid), int(ep)), show_alert=True)
            elif data == "x":
                tg("deleteMessage", {"chat_id": CHAT_ID, "message_id": msg["message_id"]})
        except Exception as exc:  # ex. "message is not modified" quand on reclique sur le même jour
            print(f"[!] Bouton : {exc}")
    try:
        tg("answerCallbackQuery", answer)
    except Exception:
        pass


# ---------- Mini serveur web (Render « Web Service ») ----------

class Ping(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Bot en ligne")

    do_HEAD = do_GET

    def log_message(self, *args):  # pas de bruit dans les logs
        pass


def start_web():
    port = os.environ.get("PORT")
    if not port:
        return
    srv = HTTPServer(("0.0.0.0", int(port)), Ping)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"Serveur web sur le port {port}")


def main():
    if not TOKEN or not CHAT_ID:
        raise SystemExit("Définis TELEGRAM_TOKEN et TELEGRAM_CHAT_ID.")

    start_web()
    init_db()
    init_airing()
    seed_db()
    print(f"Bot démarré (fuseau : {tz_label()}).")
    register_commands()
    offset = None
    last_check = 0.0
    last_sync = 0.0

    while True:
        if ANILIST_ON and time.time() - last_sync >= SYNC_EVERY:
            last_sync = time.time()
            try:
                print(f"AniList : {sync_anilist()} sorties synchronisées.")
            except Exception as exc:
                print(f"[!] Synchro AniList : {exc}")
        try:
            for update in get_updates(offset):
                offset = update["update_id"] + 1
                if "callback_query" in update:
                    handle_callback(update["callback_query"])
                    continue
                msg = update.get("message") or {}
                if str(msg.get("chat", {}).get("id")) != str(CHAT_ID):
                    continue  # on ignore tout autre chat
                text = msg.get("text", "")
                if text.startswith("/"):
                    reply = handle_command(text)
                    if reply:
                        for item in (reply if isinstance(reply, list) else [reply]):
                            send_item(item)
        except Exception as exc:
            print(f"[!] Erreur Telegram : {exc}")
            time.sleep(5)

        if time.time() - last_check >= INTERVAL:
            check_all_feeds()
            last_check = time.time()


if __name__ == "__main__":
    main()
