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

Lancement :
  pip install feedparser requests tzdata
  python rss_bot.py
"""

import html
import json
import os
import re
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
INTERVAL = int(os.environ.get("CHECK_INTERVAL", "300"))

TZ_NAME = os.environ.get("TIMEZONE", "Africa/Brazzaville")
try:
    TZ = ZoneInfo(TZ_NAME)
except Exception:  # Windows sans le paquet tzdata : Brazzaville = UTC+1 toute l'année
    TZ = timezone(timedelta(hours=1))
TZ_CITY = TZ_NAME.split("/")[-1].replace("_", " ")

BASE_DIR = Path(__file__).parent
DB_FILE = BASE_DIR / "bot.db"
FEEDS_FILE = BASE_DIR / "feeds.txt"
SOURCES_FILE = BASE_DIR / "sources.json"
SEEN_FILE = BASE_DIR / "seen.json"
API = f"https://api.telegram.org/bot{TOKEN}"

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
        {"command": "ajouter", "description": "Ajouter une série"},
        {"command": "supprimer", "description": "Supprimer une série"},
        {"command": "add", "description": "Ajouter un flux RSS"},
        {"command": "remove", "description": "Retirer un flux RSS"},
        {"command": "list", "description": "Lister les flux RSS"},
        {"command": "sources", "description": "Voir Tsundere-Raws, Erai-Raws et Thonsub"},
        {"command": "setsource", "description": "Configurer une source RSS"},
    ]
    try:
        requests.post(f"{API}/setMyCommands", json={"commands": cmds}, timeout=15)
    except requests.RequestException:
        pass


# ---------- Affichage du planning ----------

def day_view(d, page=0):
    """Retourne (texte, clavier). Avec page=None : texte complet sans boutons."""
    rel = releases_on(d)
    animes = [(s, e) for s, e in rel if s["kind"] == "anime"]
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

    for s, e in chunk:
        lines.append(f"🕐 <b>{fmt_time(s['air_time'])}</b> : {html.escape(s['title'])}  "
                     f"Saison {s['season']} · Épisode {e} {flags(s['langs'])}")
        lines.append("")
    if page == 0:
        for s, e in mangas:
            lines.append(f"📖 <b>{html.escape(s['title'])}</b> · Chapitre {e}")
    if not animes and not mangas:
        lines.append("😴 Aucune sortie prévue ce jour-là.")
    text = "\n".join(lines).strip()

    if page is None or pages == 1 and False:
        return text, None

    kb = []
    # Un bouton par épisode : bleu si disponible en VF, vert sinon
    for s, e in chunk:
        label = f"🕐{fmt_time(s['air_time'])} {s['title']} {flags(s['langs'])}"
        if len(label) > 40:
            label = label[:39] + "…"
        style = "primary" if "fr" in s["langs"].split(",") else "success"
        kb.append([{"text": label, "callback_data": f"dt:{s['id']}:{e}", "style": style}])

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


def check_feed(feed_url, seen, source_label=None):
    parsed = feedparser.parse(feed_url)
    if parsed.bozo and not parsed.entries:
        print(f"[!] Flux illisible : {feed_url}")
        return

    feed_title = html.escape(source_label or parsed.feed.get("title", feed_url))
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


# Sources prédéfinies : les URL sont à configurer par l'administrateur.
# Aucun flux n'est inventé ou activé tant que son adresse n'a pas été fournie.
SOURCE_NAMES = {
    "tsundere": "Tsundere-Raws",
    "erai": "Erai-Raws",
    "thonsub": "Thonsub",
}


def load_sources():
    if not SOURCES_FILE.exists():
        return {}
    try:
        data = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_sources(sources):
    SOURCES_FILE.write_text(json.dumps(sources, ensure_ascii=False, indent=2), encoding="utf-8")


def sources_text():
    sources = load_sources()
    lines = ["<b>📡 Sources RSS prédéfinies</b>"]
    for key, label in SOURCE_NAMES.items():
        url = sources.get(key)
        status = "🟢 Configurée" if url else "⚪ Non configurée"
        lines.append(f"{status} · <b>{label}</b>")
    lines += ["", "Configurer : <code>/setsource tsundere URL</code>",
              "ou <code>/setsource erai URL</code> / <code>/setsource thonsub URL</code>.",
              "Retirer une URL : <code>/remove tsundere</code> (ou erai / thonsub)."]
    return "\n".join(lines)


def check_all_feeds():
    feeds = load_feeds()
    sources = load_sources()
    seen = load_seen()
    # Flux classiques ajoutés avec /add.
    for feed in feeds:
        try:
            check_feed(feed, seen)
        except Exception as exc:  # un flux en panne ne doit pas bloquer les autres
            print(f"[!] Erreur sur {feed} : {exc}")
    # Sources nommées configurées séparément.
    for key, feed in sources.items():
        if key not in SOURCE_NAMES or not isinstance(feed, str) or not feed.startswith(("http://", "https://")):
            continue
        try:
            check_feed(feed, seen, SOURCE_NAMES[key])
        except Exception as exc:
            print(f"[!] Erreur sur {SOURCE_NAMES[key]} : {exc}")
    save_seen(seen)


# ---------- Commandes et boutons ----------

HELP = (
    "<b>Planning</b>\n"
    "/planning [jour] : planning interactif\n"
    "/semaine : résumé des 7 prochains jours\n"
    "/nouveautes : prochaines sorties\n"
    "/catalogue : séries enregistrées\n"
    "/ajouter : ajouter une série\n"
    "/supprimer 3 : supprimer la série n°3\n\n"
    "<b>Flux RSS</b>\n"
    "/add url · /remove url · /list\n"
    "/sources · /setsource tsundere|erai|thonsub URL"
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
    sources = load_sources()

    if cmd == "/sources":
        return sources_text()

    if cmd == "/setsource":
        fields = arg.split(maxsplit=1)
        if len(fields) != 2 or fields[0].lower() not in SOURCE_NAMES or not fields[1].startswith(("http://", "https://")):
            return ("Usage : <code>/setsource tsundere URL</code>\n"
                    "Sources : tsundere, erai, thonsub.\n"
                    "L'adresse doit être un flux RSS/Atom public et accessible.")
        key, url = fields[0].lower(), fields[1].strip()
        parsed = feedparser.parse(url)
        if parsed.bozo and not parsed.entries:
            return "Impossible de lire ce flux. Vérifie l'adresse RSS/Atom et son accessibilité."
        sources[key] = url
        save_sources(sources)
        title = html.escape(parsed.feed.get("title", SOURCE_NAMES[key]))
        return (f"✅ Source <b>{SOURCE_NAMES[key]}</b> configurée.\n"
                f"Flux détecté : {title}\nLes prochaines nouveautés seront surveillées.")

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
        key = arg.lower()
        if key in SOURCE_NAMES and key in sources:
            del sources[key]
            save_sources(sources)
            return f"Source <b>{SOURCE_NAMES[key]}</b> désactivée."
        if arg not in feeds:
            return "Flux introuvable. Utilise /list ou /sources pour voir les flux."
        feeds.remove(arg)
        save_feeds(feeds)
        return "Flux retiré."

    if cmd == "/list":
        lines = ["<b>📡 Flux suivis</b>"]
        for i, f in enumerate(feeds, 1):
            lines.append(f"{i}. {html.escape(f)}")
        for key, url in sources.items():
            if key in SOURCE_NAMES:
                lines.append(f"• <b>{SOURCE_NAMES[key]}</b> : {html.escape(url)}")
        return "\n".join(lines) if len(lines) > 1 else "Aucun flux configuré. Utilise /add ou /setsource."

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
            elif data == "x":
                tg("deleteMessage", {"chat_id": CHAT_ID, "message_id": msg["message_id"]})
        except Exception as exc:  # ex. "message is not modified" quand on reclique sur le même jour
            print(f"[!] Bouton : {exc}")
    try:
        tg("answerCallbackQuery", answer)
    except Exception:
        pass


def main():
    if not TOKEN or not CHAT_ID:
        raise SystemExit("Définis TELEGRAM_TOKEN et TELEGRAM_CHAT_ID.")

    init_db()
    print(f"Bot démarré (fuseau : {tz_label()}).")
    register_commands()
    offset = None
    last_check = 0.0

    while True:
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
