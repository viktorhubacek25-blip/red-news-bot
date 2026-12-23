#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Red News bot – posílá do Telegramu jen zprávy s velkým dopadem na USD, indexy a komodity.

Jeden běh = stáhne zdroje, ohodnotí headliny, pošle nové důležité zprávy,
zkontroluje ekonomický kalendář (ranní přehled + upozornění před událostí) a uloží stav.
Bez externích knihoven – jen standardní Python 3.10+.

Použití:
  python news_bot.py            # běžný běh (GitHub Actions každých 5 min)
  python news_bot.py --test     # testovací zpráva + stav zdrojů + ukázka skórování
  python news_bot.py --dry-run  # nic neposílá, jen vypíše do konzole
"""
import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import config as C

TZ = ZoneInfo(C.TIMEZONE)
UTC = timezone.utc
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0 Safari/537.36 RedNewsBot/1.0"
)
FLAGS = {
    "USD": "🇺🇸", "EUR": "🇪🇺", "GBP": "🇬🇧", "JPY": "🇯🇵", "CNY": "🇨🇳", "CAD": "🇨🇦",
    "AUD": "🇦🇺", "NZD": "🇳🇿", "CHF": "🇨🇭", "ALL": "🌐",
}
CZ_DAYS = ["pondělí", "úterý", "středa", "čtvrtek", "pátek", "sobota", "neděle"]
STOPWORDS = set(
    "a an the of to in on for at by with from as is are was were be been it its this that and or "
    "but not no vs versus says said say after before over under amid into than more less up down "
    "us u.s. new year m/m y/y q/q mm yy qq".split()
)
FLAGS_I = re.IGNORECASE

# ---------------------------------------------------------------------------
# Předkompilované vzory
# ---------------------------------------------------------------------------
MUST_RE = [re.compile(p, FLAGS_I) for p in C.MUST_SEND]
GROUPS_RE = [(w, [re.compile(p, FLAGS_I) for p in pats]) for w, pats in C.KEYWORD_GROUPS]
NEG_RE = [re.compile(p, FLAGS_I) for p in C.NEGATIVE_PATTERNS]
FALLBACK_SKIP_RE = re.compile(C.FALLBACK_SKIP, FLAGS_I) if getattr(C, "FALLBACK_SKIP", None) else None
FALLBACK_KEEP_RE = re.compile(C.FALLBACK_KEEP, FLAGS_I) if getattr(C, "FALLBACK_KEEP", None) else None
GOLD_NEWS_RE = re.compile(getattr(C, "GOLD_NEWS_PATTERN", r"\bgold\b"), FLAGS_I)
NEG_EXEMPT_RE = re.compile(C.NEGATIVE_EXEMPT, FLAGS_I) if getattr(C, "NEGATIVE_EXEMPT", None) else None
DATA_RE = re.compile(C.DATA_RELEASE_PATTERN, FLAGS_I)
TAGS_RE = [(label, re.compile(p, FLAGS_I)) for label, p in C.ASSET_TAGS]
TOPICS_RE = [(n, re.compile(p, FLAGS_I), h) for n, p, h in getattr(C, "TOPIC_COOLDOWNS", [])]
_CW = getattr(C, "COMPANY_WATCH", None) or {}
COMPANIES_RE = [(n, re.compile(p, FLAGS_I)) for n, p in _CW.get("companies", [])]
CW_GROUPS_RE = [(w, [re.compile(p, FLAGS_I) for p in pats]) for w, pats in _CW.get("groups", [])]
if _CW.get("cooldown_hours"):
    TOPICS_RE += [(f"firma {n}", r, _CW["cooldown_hours"]) for n, r in COMPANIES_RE]
CAL_ALWAYS_RE = [re.compile(p, FLAGS_I) for p in C.CALENDAR_ALWAYS]


def log(*a):
    print(datetime.now(TZ).strftime("%H:%M:%S"), *a, flush=True)


def now_utc():
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Stav (ukládá se mezi běhy přes GitHub Actions cache)
# ---------------------------------------------------------------------------
def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        st = {}
    st.setdefault("initialized", False)
    st.setdefault("seen", {})
    st.setdefault("sent", [])
    st.setdefault("reminded", {})
    st.setdefault("summary_date", "")
    st.setdefault("evening_date", "")
    st.setdefault("weekly_key", "")
    st.setdefault("week_log", [])
    st.setdefault("calendar", {"fetched_at": 0, "events": []})
    st.setdefault("health", {})
    st.setdefault("topic_sent", {})
    for k in ("etf_snap", "etf_snap_date", "flows_date", "flows_day", "flows_fund_day", "flows_week"):
        st.pop(k, None)  # toky do ETF zrušeny (12/2026)
    return st


def save_state(st, path):
    t = time.time()
    st["seen"] = {k: v for k, v in st["seen"].items() if t - v < 4 * 86400}
    st["sent"] = [s for s in st["sent"] if t - s["t"] < 2 * 86400][-300:]
    st["reminded"] = {k: v for k, v in st["reminded"].items() if t - v < 8 * 86400}
    st["week_log"] = [w for w in st.get("week_log", []) if t - w["t"] < 9 * 86400][-500:]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Stahování a parsování feedů
# ---------------------------------------------------------------------------
def fetch(url, timeout=20):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/xml, application/json, text/xml, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _text(el):
    if el is None:
        return ""
    return "".join(el.itertext()).strip()


def _clean(s):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    return re.sub(r"\s+", " ", s).strip()


def _parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return d.astimezone(UTC)


def parse_feed(raw, source):
    """Vrátí seznam položek {id,title,link,published,publisher,source,trust}."""
    root = ET.fromstring(raw)
    atom = "{http://www.w3.org/2005/Atom}"
    items = []
    nodes = root.iter("item")
    is_atom = False
    nodes = list(nodes)
    if not nodes:
        nodes = list(root.iter(atom + "entry"))
        is_atom = True
    for n in nodes:
        if is_atom:
            title = _clean(_text(n.find(atom + "title")))
            link_el = n.find(atom + "link")
            link = link_el.get("href", "") if link_el is not None else ""
            guid = _text(n.find(atom + "id")) or link
            pub = _parse_date(_text(n.find(atom + "updated")) or _text(n.find(atom + "published")))
            publisher = ""
        else:
            title = _clean(_text(n.find("title")))
            desc = _clean(_text(n.find("description")))
            if source.get("trump"):
                # Truth Social: text příspěvku je v popisu, titulek bývá generický
                title = desc or title
                if not title or re.fullmatch(r"(RT[: ].*|https?://\S+|\[No Title\].*)", title):
                    continue
            link = _text(n.find("link"))
            guid = _text(n.find("guid")) or link
            pub = _parse_date(_text(n.find("pubDate")) or _text(n.find("{http://purl.org/dc/elements/1.1/}date")))
            publisher = _text(n.find("source"))
        if not title:
            continue
        # Úklid titulků
        title = re.sub(r"^FinancialJuice:\s*", "", title, flags=FLAGS_I)
        if source.get("google") and publisher and title.endswith(" - " + publisher):
            title = title[: -len(" - " + publisher)].strip()
        items.append(
            {
                "id": (guid or link or title)[:300],
                "title": title,
                "link": link.strip(),
                "published": pub.timestamp() if pub else None,
                "publisher": publisher or source["name"],
                "source": source["name"],
                "trust": source.get("trust", 0),
                "trump": bool(source.get("trump")),
            }
        )
    return items


def collect_items(st, alerts_out):
    """Stáhne všechny zdroje, aktualizuje jejich zdraví. Vrátí seznam položek."""
    all_items = []
    for src in C.SOURCES:
        h = st["health"].setdefault(src["name"], {"fails": 0, "alerted": False, "error": "", "count": 0})
        if src.get("google"):
            time.sleep(1.5)  # Google News při rychlých dotazech vrací 429
        try:
            items = parse_feed(fetch(src["url"]), src)
            all_items.extend(items)
            if h.get("alerted"):
                alerts_out.append(f"✅ Zdroj <b>{html.escape(src['name'])}</b> zase funguje.")
            h.update(fails=0, alerted=False, error="", count=len(items))
            log(f"OK   {src['name']}: {len(items)} položek")
        except Exception as e:  # noqa: BLE001 – jeden rozbitý zdroj nesmí shodit bota
            h["fails"] = h.get("fails", 0) + 1
            h["error"] = f"{type(e).__name__}: {e}"[:200]
            h["count"] = 0
            log(f"FAIL {src['name']}: {h['error']}")
            # Po ~1 hodině nepřetržitých chyb (12 běhů) jednou upozorni
            if h["fails"] >= 12 and not h.get("alerted"):
                h["alerted"] = True
                alerts_out.append(
                    f"⚠️ Zdroj <b>{html.escape(src['name'])}</b> hodinu nefunguje: "
                    f"<code>{html.escape(h['error'])}</code>"
                )
    return all_items


# ---------------------------------------------------------------------------
# Skórování
# ---------------------------------------------------------------------------
NORMALIZE = [
    (r"\bper ?cent\b", "%"), (r"(\d)\s+%", r"\1%"), (r"\beuropean union\b", "eu"),
    (r"\bfederal reserve\b", "fed"), (r"\bunited states\b|\bu\.s\.\b", "us"),
    (r"\bbasis points?\b|\bbps?\b", "bp"), (r"\bcrude oil\b", "oil"), (r"\bbillion\b", "bn"),
    (r"\bmillion\b", "mn"), (r"\bannounces?\b|\bannounced\b|\bunveils?\b", "announce"),
    (r"\bimposes?\b|\bslaps?\b", "impose"), (r"\bcuts\b", "cut"), (r"\bhikes\b|\braises\b", "hike"),
]
NORMALIZE_RE = [(re.compile(p, FLAGS_I), r) for p, r in NORMALIZE]
ENTITIES = {
    "fed", "fomc", "ecb", "boj", "boe", "pboc", "snb", "rba", "boc", "rbnz", "opec", "opec+",
    "us", "eu", "china", "japan", "uk", "germany", "france", "canada", "russia", "iran", "israel",
    "ukraine", "india", "mexico", "eurozone", "oil", "gold", "silver", "copper", "gas",
}


def tokens(s):
    s = s.lower()
    for r, rep in NORMALIZE_RE:
        s = r.sub(rep, s)
    words = re.findall(r"[a-z0-9][a-z0-9\-\.%/+]*", s)
    return {w.strip(".") for w in words if w.strip(".") and w not in STOPWORDS and len(w) > 1}


def similarity(a, b):
    """Max z Jaccardu a 'overlap' koeficientu (krátký titulek obsažený v delším)."""
    if not a or not b:
        return 0.0
    # Různé instituce/země = různé zprávy (Fed vs ECB)
    ea, eb = a & ENTITIES, b & ENTITIES
    if ea and eb and not (ea & eb):
        return 0.0
    # Obě mají čísla, ale žádné společné = různá data (CPI m/m 0.4% vs y/y 3.1%)
    na = {w for w in a if re.search(r"\d", w)}
    nb_ = {w for w in b if re.search(r"\d", w)}
    if na and nb_ and not (na & nb_):
        return 0.0
    inter = len(a & b)
    jac = inter / len(a | b)
    small = min(len(a), len(b))
    overlap = inter / small if small >= 4 else 0.0
    return max(jac, overlap * 0.85)


def calendar_keywords(title):
    junk = {"m/m", "y/y", "q/q", "change", "rate", "flash", "prelim", "final", "s", "the", "and", "of", "index"}
    return {w for w in re.findall(r"[a-z][a-z\-]+", title.lower()) if w not in junk and len(w) >= 3}


REL_RE = re.compile(C.REQUIRE_RELEVANCE, FLAGS_I) if getattr(C, "REQUIRE_RELEVANCE", None) else None


def score_item(item, active_events, relevance=True):
    t = item["title"]
    reasons = []
    if relevance and REL_RE and not item.get("trump") and not REL_RE.search(t):
        return 0, ["mimo USD/komodity"]
    if relevance and getattr(C, "SKIP_DATA_RELEASES", False):
        if DATA_RE.search(t) and re.search(r"\d", t):
            return 0, ["výsledek dat"]
        low0 = t.lower()
        for ev in active_events:
            kws = calendar_keywords(ev["title"])
            if kws and any(k in low0 for k in kws):
                return 0, ["výsledek dat (kalendář)"]
    for r in MUST_RE:
        if r.search(t):
            return 99, ["MUST"]
    score = 0
    for weight, pats in GROUPS_RE:
        hits = sum(1 for r in pats if r.search(t))
        if hits:
            score += min(hits * weight, 2 * weight)
            reasons.append(f"+{min(hits * weight, 2 * weight)}")
    # Velké tech / AI firmy: zmínka + katalyzátory (vyšetřování, CEO, výsledky, Čína…)
    company = next((n for n, r in COMPANIES_RE if r.search(t)), None)
    if company:
        score += _CW.get("weight", 0)
        reasons.append(f"{company}+{_CW.get('weight', 0)}")
        for weight, pats in CW_GROUPS_RE:
            hits = sum(1 for r in pats if r.search(t))
            if hits:
                score += min(hits * weight, 2 * weight)
                reasons.append(f"kat+{min(hits * weight, 2 * weight)}")
    if DATA_RE.search(t) and re.search(r"\d", t):
        score += C.DATA_RELEASE_BONUS
        reasons.append("data")
    score += item.get("trust", 0)
    pub = (item.get("publisher") or "").lower()
    for name, bonus in C.PUBLISHER_TRUST.items():
        if name in pub:
            score += bonus
            reasons.append(f"src+{bonus}")
            break
    low = t.lower()
    for ev in active_events:
        kws = calendar_keywords(ev["title"])
        if kws and any(k in low for k in kws) and re.search(r"\d", t):
            score += C.CALENDAR_MATCH_BONUS
            reasons.append("kalendář")
            break
    if any(r.search(t) for r in NEG_RE) and not (NEG_EXEMPT_RE and NEG_EXEMPT_RE.search(t)):
        score -= C.NEGATIVE_PENALTY
        reasons.append("šum")
    if item.get("trump"):
        if score >= 4:  # jen příspěvky s tržním tématem
            score += getattr(C, "TRUMP_BONUS", 3)
            reasons.append("trump")
        else:
            score = min(score, 0)
    return score, reasons


def asset_tags(title):
    return [label for label, r in TAGS_RE if r.search(title)]


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------
class Telegram:
    def __init__(self, dry_run=False):
        self.dry = dry_run
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if not self.dry and (not self.token or not self.chat):
            sys.exit(
                "Chybí TELEGRAM_BOT_TOKEN nebo TELEGRAM_CHAT_ID. "
                "Nastav je v GitHubu: Settings → Secrets and variables → Actions."
            )

    def send(self, text, silent=False):
        if self.dry:
            print("\n----- TELEGRAM -----\n" + text + "\n--------------------")
            return True
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        for chunk in split_message(text):
            body = json.dumps(
                {
                    "chat_id": self.chat,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": not C.LINK_PREVIEW,
                    "disable_notification": silent,
                }
            ).encode()
            sent = False
            for _attempt in range(3):
                req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=30) as r:
                        r.read()
                    sent = True
                    break
                except TimeoutError as e:
                    # Požadavek dorazil, jen Telegram neodpověděl včas → zpráva nejspíš
                    # odešla. Opakování by poslalo duplikát (stalo se 19. 11.), proto ne.
                    log(f"Telegram neodpověděl včas ({e}) – považuji za odesláno, neopakuji")
                    sent = True
                    break
                except urllib.error.HTTPError as e:
                    detail = e.read().decode(errors="ignore")
                    if e.code == 429:
                        wait = json.loads(detail).get("parameters", {}).get("retry_after", 3)
                        time.sleep(min(int(wait), 30))
                        continue
                    log(f"Telegram chyba {e.code}: {detail}")
                    return False
                except Exception as e:  # noqa: BLE001  (spojení se nenavázalo → bezpečné opakovat)
                    log(f"Telegram chyba: {e}")
                    time.sleep(2)
            if not sent:
                return False
            time.sleep(0.4)
        return True


    def api(self, method, payload=None):
        """Obecné volání Telegram Bot API (vrací 'result' nebo None)."""
        if self.dry:
            return getattr(self, "fake_" + method, None)
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        body = json.dumps(payload or {}).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read()).get("result")
        except Exception as e:  # noqa: BLE001
            log(f"Telegram {method} chyba: {e}")
            return None


def setup_bot_profile(tg):
    """Nastaví botovi jméno (BOT_NAME) a profilovou fotku (BOT_AVATAR) přes Bot API."""
    me = tg.api("getMe") or {}
    log(f"Bot: @{me.get('username', '?')} – současné jméno „{me.get('first_name', '?')}“")
    name = getattr(C, "BOT_NAME", "")
    if name:
        ok = tg.api("setMyName", {"name": name})
        log(f"setMyName „{name}“: {'OK' if ok else 'chyba'}")
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), getattr(C, "BOT_AVATAR", "assets/avatar.jpg"))
    with open(path, "rb") as f:
        img = f.read()
    boundary = "----rednews" + str(int(time.time()))
    photo = json.dumps({"type": "static", "photo": "attach://avatar"})
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"\r\n\r\n{photo}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"avatar\"; filename=\"avatar.jpg\"\r\n"
            f"Content-Type: image/jpeg\r\n\r\n").encode() + img + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{tg.token}/setMyProfilePhoto", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                log(f"setMyProfilePhoto: {r.read().decode(errors='ignore')[:200]}")
            return
        except urllib.error.HTTPError as e:
            log(f"setMyProfilePhoto chyba {e.code}: {e.read().decode(errors='ignore')[:300]}")
            return
        except Exception as e:  # noqa: BLE001
            log(f"setMyProfilePhoto pokus {attempt + 1}: {e}")
            time.sleep(5)


def split_message(text, limit=3900):
    if len(text) <= limit:
        return [text]
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        parts.append(cur)
    return parts


def is_quiet(local_now):
    if not C.QUIET_HOURS:
        return False
    a, b = C.QUIET_HOURS
    h = local_now.hour
    return (a <= h < b) if a < b else (h >= a or h < b)


def fmt_time(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M") if ts else ""


# ---------------------------------------------------------------------------
# Překlad (bezplatný Google Translate, záloha MyMemory, jinak originál)
# ---------------------------------------------------------------------------
_TR_CACHE = {}


def translate(text):
    target = getattr(C, "TRANSLATE_TO", None)
    if not target or not text:
        return text
    if text in _TR_CACHE:
        return _TR_CACHE[text]
    q = urllib.parse.quote(text)
    out = None
    try:
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl={target}&dt=t&q={q}"
        data = json.loads(fetch(url, timeout=10))
        out = "".join(seg[0] for seg in data[0] if seg and seg[0]).strip()
    except Exception as e:  # noqa: BLE001
        log(f"Překlad Google selhal: {e}")
        try:
            url = f"https://api.mymemory.translated.net/get?q={q}&langpair=en|{target}"
            data = json.loads(fetch(url, timeout=10))
            cand = (data.get("responseData") or {}).get("translatedText") or ""
            if cand and "MYMEMORY WARNING" not in cand.upper():
                out = html.unescape(cand).strip()
        except Exception as e2:  # noqa: BLE001
            log(f"Překlad MyMemory selhal: {e2}")
    if not out and getattr(C, "TRANSLATE_AI_FALLBACK", True):
        # Poslední záloha: Claude Haiku (stojí zlomek centu za titulek)
        cand = call_claude(
            "Přelož tento finanční titulek z angličtiny do češtiny. Zachovej jména, čísla a zkratky. "
            "Odpověz jen samotným překladem, bez uvozovek a komentáře.\n\n" + text,
            max_tokens=1024, model=getattr(C, "TRANSLATE_AI_MODEL", "claude-haiku-5-5"),
            effort="low", timeout=30,
        )
        if cand:
            out = cand.strip().strip('"„“').splitlines()[0].strip()
            log("Překlad přes Claude Haiku")
    out = out or text
    _TR_CACHE[text] = out
    return out


def display_title(item):
    """Vrátí (titulek k zobrazení, originál nebo None)."""
    tr = (item.get("ai") or {}).get("cz") or translate(item["title"])
    if tr != item["title"] and getattr(C, "SHOW_ORIGINAL", False):
        return tr, item["title"]
    return tr, None


def _short(text, limit=450):
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + " …"


def format_alert(item, score):
    if item.get("trump"):
        item = dict(item, title=_short(item["title"]))
    shown, original = display_title(item)
    if item.get("trump"):
        shown = "Trump (Truth Social): " + shown
    tags = asset_tags(item["title"])
    meta = " · ".join(x for x in [html.escape(item["publisher"]), fmt_time(item.get("published"))] if x)
    lines = [f"{ai_icon(item['ai']) if item.get('ai') else '🔴'} <b>{html.escape(shown)}</b>"]
    if original:
        lines.append(f"<i>{html.escape(original)}</i>")
    if item.get("ai"):
        lines.append(ai_badge(item["ai"]))
    if tags:
        lines.append(" · ".join(tags))
    tail = f"<i>{meta}</i>"
    if item.get("link"):
        tail += f' · <a href="{html.escape(item["link"], quote=True)}">otevřít</a>'
    if not item.get("ai"):
        tail += f" · <i>skóre {score if score < 99 else 'MAX'}</i>"
    lines.append(tail)
    return "\n".join(lines)


def format_digest(scored):
    lines = [f"🔴 <b>{len(scored)} důležitých zpráv</b>"]
    for score, item in scored:
        link = html.escape(item.get("link", ""), quote=True)
        if item.get("trump"):
            item = dict(item, title=_short(item["title"], 250))
        shown, _ = display_title(item)
        if item.get("trump"):
            shown = "Trump: " + shown
        t = html.escape(shown)
        src = html.escape(item["publisher"])
        entry = f'• <a href="{link}">{t}</a>' if link else f"• {t}"
        lines.append(f"{entry} <i>({src}, {fmt_time(item.get('published'))})</i>")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Ekonomický kalendář
# ---------------------------------------------------------------------------
def refresh_calendar(st, force=False):
    cal = st["calendar"]
    if not force and time.time() - cal.get("fetched_at", 0) < C.CALENDAR_REFRESH_MINUTES * 60:
        return cal["events"], True
    h = st["health"].setdefault("Kalendář (ForexFactory)", {"fails": 0, "alerted": False, "error": "", "count": 0})
    try:
        events = parse_calendar(json.loads(fetch(C.CALENDAR_URL)))
        cal.update(fetched_at=time.time(), events=events)
        h.update(fails=0, error="", count=len(events))
        log(f"OK   Kalendář: {len(events)} sledovaných událostí")
        return events, True
    except Exception as e:  # noqa: BLE001
        h["fails"] = h.get("fails", 0) + 1
        h["error"] = f"{type(e).__name__}: {e}"[:200]
        # Při chybě zkus znovu za 10 min, ne hned (limit feedu)
        cal["fetched_at"] = time.time() - (C.CALENDAR_REFRESH_MINUTES - 10) * 60
        log(f"FAIL Kalendář: {h['error']}")
        return cal["events"], False


def parse_calendar(data):
    """Z ForexFactory JSON vybere sledované červené události a svátky."""
    events = []
    for e in data:
        title = e.get("title", "")
        cur = e.get("country", "")
        holiday = e.get("impact") == "Holiday"
        if holiday:
            if cur not in getattr(C, "HOLIDAY_CURRENCIES", []):
                continue
        else:
            always = any(r.search(title) for r in CAL_ALWAYS_RE)
            if not always and (e.get("impact") not in C.CALENDAR_IMPACTS or cur not in C.CALENDAR_CURRENCIES):
                continue
            if always and cur not in C.CALENDAR_CURRENCIES and cur != "ALL":
                continue
        try:
            dt = datetime.fromisoformat(e["date"])
        except (KeyError, ValueError):
            continue
        events.append(
            {
                "key": f"{cur}|{title}|{e['date']}",
                "title": title,
                "country": cur,
                "ts": dt.astimezone(UTC).timestamp(),
                # 00:00 v čase zdroje = "celý den / tentative"
                "all_day": holiday or (dt.hour == 0 and dt.minute == 0),
                "holiday": holiday,
                # datum události v čase zdroje (svátky platí celý den daného data)
                "date": dt.date().isoformat(),
                "impact": e.get("impact", ""),
                "forecast": e.get("forecast", ""),
                "previous": e.get("previous", ""),
                "actual": e.get("actual", ""),
            }
        )
    events.sort(key=lambda x: x["ts"])
    return events


# ---------------------------------------------------------------------------
# ForexFactory web (libovolný týden včetně skutečných hodnot)
# ---------------------------------------------------------------------------
NY_TZ = ZoneInfo("America/New_York")
FF_IMPACT = {"high": "High", "medium": "Medium", "low": "Low", "holiday": "Holiday", "non-economic": "Non-Economic"}


def ff_week_url(monday):
    sunday = monday - timedelta(days=1)
    return f"https://www.forexfactory.com/calendar?week={sunday.strftime('%b').lower()}{sunday.day}.{sunday.year}"


def _extract_days_json(page):
    k = page.find("days: [")
    if k < 0:
        raise ValueError("na stránce chybí data kalendáře")
    i = page.index("[", k)
    depth, in_s, esc = 0, False, False
    for p in range(i, len(page)):
        c = page[p]
        if in_s:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_s = False
            continue
        if c == '"':
            in_s = True
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                return json.loads(page[i:p + 1])
    raise ValueError("nedokončená data kalendáře")


def fetch_browser(url, timeout=25):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/131.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_html(url):
    return fetch_browser(url).decode("utf-8", "ignore")


def ff_week_events(monday):
    """Stáhne týden z forexfactory.com a vrátí události ve formátu parse_calendar (i s Actual)."""
    page = fetch_html(ff_week_url(monday))
    raw = []
    for day in _extract_days_json(page):
        for e in day.get("events", []):
            dl = e.get("dateline")
            if not dl:
                continue
            dt = datetime.fromtimestamp(dl, NY_TZ)
            if not re.search(r"\d:\d\d", e.get("timeLabel") or ""):
                dt = dt.replace(hour=0, minute=0)  # All Day / Tentative
            raw.append({
                "title": e.get("name", ""),
                "country": e.get("currency", ""),
                "date": dt.isoformat(),
                "impact": FF_IMPACT.get((e.get("impactName") or "").lower(), e.get("impactName", "")),
                "forecast": e.get("forecast", ""),
                "previous": e.get("previous", ""),
                "actual": e.get("actual", ""),
            })
    return parse_calendar(raw)


def event_date(ev):
    """Datum události v místním čase (svátky/celodenní podle data zdroje)."""
    if ev.get("all_day") and ev.get("date"):
        return datetime.fromisoformat(ev["date"]).date()
    return datetime.fromtimestamp(ev["ts"], TZ).date()


def daily_only(events):
    """Události pro denní přehledy/upozornění – jen měny z DAILY_CURRENCIES."""
    cur = set(getattr(C, "DAILY_CURRENCIES", C.CALENDAR_CURRENCIES)) | {"ALL"}
    return [e for e in events if e["country"] in cur]


def with_actuals(events, local_now):
    """Doplní skutečné hodnoty z forexfactory.com (aktuální týden)."""
    monday = local_now.date() - timedelta(days=local_now.weekday())
    try:
        web = ff_week_events(monday)
    except Exception as e:  # noqa: BLE001
        log(f"FAIL ForexFactory web (výsledky): {e}")
        return events
    out = []
    for ev in events:
        m = next((w for w in web if w["country"] == ev["country"] and w["title"] == ev["title"]
                  and abs(w["ts"] - ev["ts"]) < 300), None)
        out.append(dict(ev, actual=m["actual"]) if m and m.get("actual") else ev)
    return out


def _num(v):
    m = re.search(r"-?\d+(\.\d+)?", (v or "").replace(",", ""))
    return float(m.group()) if m else None


def fmt_result_line(ev):
    a, f = ev.get("actual", ""), ev.get("forecast", "")
    na, nf = _num(a), _num(f)
    if na is not None and nf is not None:
        cmp_ = "▲ nad odhadem" if na > nf else ("▼ pod odhadem" if na < nf else "= v souladu s odhadem")
    else:
        cmp_ = ""
    flag = FLAGS.get(ev["country"], "")
    line = f"{flag} <b>{html.escape(ev['title'])}: {html.escape(a)}</b>"
    extra = [x for x in [f"odhad {html.escape(f)}" if f else "", f"předch. {html.escape(ev.get('previous', ''))}" if ev.get("previous") else ""] if x]
    if extra:
        line += f" <i>({', '.join(extra)})</i>"
    if cmp_:
        line += f"\n   {cmp_}"
    return line


def fmt_event_line(ev, with_day=False):
    d = event_date(ev)
    flag = FLAGS.get(ev["country"], "")
    prefix = f"{CZ_DAYS[d.weekday()][:2]} {d.day}. " if with_day else ""
    if ev.get("holiday"):
        return (f"🏦 <b>{prefix}celý den</b> {flag} {ev['country']} – {html.escape(ev['title'])} "
                f"<i>(svátek, banky zavřené → nižší likvidita)</i>")
    when = "celý den" if ev["all_day"] else datetime.fromtimestamp(ev["ts"], TZ).strftime("%H:%M")
    extra = []
    if ev.get("actual"):
        extra.append(f"<b>skutečnost {html.escape(ev['actual'])}</b>")
    if ev.get("forecast"):
        extra.append(f"odhad {html.escape(ev['forecast'])}")
    if ev.get("previous"):
        extra.append(f"předch. {html.escape(ev['previous'])}")
    dot = "🔴" if ev["impact"] == "High" else "🟠"
    line = f"{dot} <b>{prefix}{when}</b> {flag} {html.escape(ev['title'])}"
    if extra:
        line += f" <i>({', '.join(extra)})</i>"
    return line


def day_summary(events, day, label, week_outlook=False):
    """Přehled jednoho dne: svátky nahoře, pak události podle času."""
    todays = [e for e in events if event_date(e) == day]
    hol = [e for e in todays if e.get("holiday")]
    evs = [e for e in todays if not e.get("holiday")]
    lines = [f"📅 <b>Červené události {label} – {CZ_DAYS[day.weekday()]} {day.day}. {day.month}.</b>"]
    lines += [fmt_event_line(e) for e in hol]
    if evs:
        lines += [fmt_event_line(e) for e in evs]
    else:
        lines.append("Žádné červené události pro sledované měny.")
    if week_outlook:
        rest = [e for e in events if event_date(e) > day]
        if rest:
            lines += ["", "🗓 <b>Zbytek týdne</b>"] + [fmt_event_line(e, with_day=True) for e in rest]
    lines.append('\n<a href="https://www.forexfactory.com/calendar">ForexFactory kalendář</a>')
    return "\n".join(lines)


def daily_summary(events, local_now):
    today = local_now.date()
    return day_summary(events, today, "dnes",
                       week_outlook=C.WEEKLY_OUTLOOK_ON_MONDAY and today.weekday() == 0)


def evening_summary(events, local_now, with_markets=False):
    """Večerní přehled: v pracovní dny výsledky trhů + kalendář na zítřek."""
    tomorrow = local_now.date() + timedelta(days=1)
    parts = []
    if with_markets and local_now.weekday() < 5 and getattr(C, "EVENING_MARKETS", True):
        try:
            parts.append(markets_today_text(local_now))
        except Exception as e:  # noqa: BLE001
            log(f"Trhy dnes selhaly: {e}")
    has_any = any(event_date(e) == tomorrow for e in events)
    if has_any or tomorrow.weekday() < 5:
        # V neděli večer přidej výhled celého týdne
        week = C.WEEKLY_OUTLOOK_ON_MONDAY and tomorrow.weekday() == 0
        parts.append(day_summary(events, tomorrow, "zítra", week_outlook=week))
    elif parts:
        parts.append("📅 <b>Zítra víkend</b> – žádné červené události.")
    return "\n\n".join(parts) if parts else None


def send_results(st, events, local_now, tg, silent):
    """Po zveřejnění červené události pošle skutečnost vs. odhad (z forexfactory.com)."""
    if not getattr(C, "SEND_RESULTS", True):
        return
    t = time.time()
    sent = st.setdefault("results_sent", {})
    pending = [e for e in events if not e["all_day"] and e["impact"] == "High" and e["key"] not in sent
               and 60 <= t - e["ts"] <= 3 * 3600]
    if not pending:
        return
    enriched = {e["key"]: e for e in with_actuals(pending, local_now)}
    by_time = {}
    for e in pending:
        ev = enriched.get(e["key"], e)
        if ev.get("actual"):
            by_time.setdefault(ev["ts"], []).append(ev)
        elif t - e["ts"] > 2.5 * 3600:
            sent[e["key"]] = t  # výsledek se neobjevil, vzdát
    for ts, evs in sorted(by_time.items()):
        lines = [f"📊 <b>Výsledky ({fmt_time(ts)})</b>"] + [fmt_result_line(e) for e in evs]
        if tg.send("\n".join(lines), silent=silent):
            for e in evs:
                sent[e["key"]] = t


def calendar_tasks(st, all_events, local_now, tg, silent):
    events = daily_only(all_events)
    today = local_now.date().isoformat()
    # Ranní přehled
    if C.DAILY_SUMMARY_HOUR is not None:
        if local_now.hour >= C.DAILY_SUMMARY_HOUR and st["summary_date"] != today:
            if tg.send(daily_summary(events, local_now), silent=silent):
                st["summary_date"] = today
        # Ranní 💰 za včerejšek (zkouší znovu každý běh, do 11:00 to vzdá)
        if (getattr(C, "MARKET_VALUE_MORNING", False) and local_now.hour >= C.DAILY_SUMMARY_HOUR
                and st.get("value_date") != today
                and local_now.weekday() in getattr(C, "MARKET_VALUE_MORNING_DAYS", [1, 2, 3, 4, 5])):
            try:
                msg = morning_value_text(local_now)
                if msg is None or tg.send(msg, silent=silent):
                    st["value_date"] = today
            except Exception as e:  # noqa: BLE001
                log(f"Ranní 💰 selhalo: {e}")
                if local_now.hour >= 11:
                    st["value_date"] = today
    # Večerní přehled na zítřek
    eh = getattr(C, "EVENING_SUMMARY_HOUR", None)
    if eh is not None and local_now.hour >= eh and st.get("evening_date") != today:
        msg = evening_summary(events, local_now, with_markets=True)
        if msg is None or tg.send(msg, silent=silent):
            st["evening_date"] = today
            # Hned za ním 💰 za dnešek (jen v pracovní dny)
            if getattr(C, "MARKET_VALUE_EVENING", False) and local_now.weekday() < 5:
                try:
                    value = evening_value_text(local_now)
                    if value:
                        tg.send(value, silent=silent)
                except Exception as e:  # noqa: BLE001
                    log(f"Večerní 💰 selhalo: {e}")
    # Nedělní slovníček zkratek
    gw = getattr(C, "GLOSSARY_WEEKDAY", None)
    if (gw is not None and local_now.weekday() == gw and local_now.hour >= getattr(C, "GLOSSARY_HOUR", 18)
            and st.get("glossary_date") != today):
        try:
            if tg.send(glossary_text(local_now, all_events), silent=silent):
                st["glossary_date"] = today
        except Exception as e:  # noqa: BLE001
            log(f"Slovníček selhal (zkusím příště): {e}")
    # Souhrn zpráv dne po kategoriích (po zavření US trhu)
    dh = getattr(C, "DAY_DIGEST_HOUR", None)
    if (dh is not None and (local_now.hour, local_now.minute) >= (int(dh), round(dh % 1 * 60))
            and st.get("digest_date") != today
            and local_now.weekday() in getattr(C, "DAY_DIGEST_DAYS", [0, 1, 2, 3, 4])):
        try:
            msg = day_digest(st, local_now)
            try:
                extra = bias_eval_lines(st, local_now)
            except Exception as e:  # noqa: BLE001
                extra = []
                log(f"Vyhodnocení biasu selhalo: {e}")
            if extra:
                msg = "\n".join(([msg] if msg else []) + extra).strip()
            if msg is None or tg.send(msg, silent=silent):
                st["digest_date"] = today
        except Exception as e:  # noqa: BLE001
            log(f"Souhrn dne selhal (zkusím příště): {e}")
    # Upozornění před událostí (seskupené podle času)
    t = time.time()
    due = [
        e
        for e in events
        if not e["all_day"]
        and e["key"] not in st["reminded"]
        and 0 < (e["ts"] - t) / 60 <= C.REMIND_MINUTES_BEFORE + 5
    ]
    by_time = {}
    for e in due:
        by_time.setdefault(e["ts"], []).append(e)
    for ts, evs in sorted(by_time.items()):
        mins = max(1, round((ts - t) / 60))
        lines = [f"⏰ <b>Za {mins} min ({fmt_time(ts)})</b>"] + [fmt_event_line(e) for e in evs]
        if tg.send("\n".join(lines), silent=silent):
            for e in evs:
                st["reminded"][e["key"]] = t
    send_results(st, events, local_now, tg, silent)
    st["results_sent"] = {k: v for k, v in st.get("results_sent", {}).items() if t - v < 8 * 86400}
    # Události, které právě vycházejí → bonus pro headliny s výsledkem
    return [e for e in events if not e["all_day"] and -5 * 60 <= t - e["ts"] <= 60 * 60]


# ---------------------------------------------------------------------------
# Týdenní souhrn
# ---------------------------------------------------------------------------
def _closes_yahoo(symbol):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range=1mo&interval=1d"
    data = json.loads(fetch(url, timeout=15))
    res = data["chart"]["result"][0]
    ts = res.get("timestamp") or []
    closes = res["indicators"]["quote"][0].get("close") or []
    out = [(datetime.fromtimestamp(t, UTC).date(), c) for t, c in zip(ts, closes) if c is not None]
    if not out:
        raise ValueError("prázdná data")
    return out


def _closes_stooq(symbol):
    url = f"https://stooq.com/q/d/l/?s={urllib.parse.quote(symbol)}&i=d"
    text = fetch(url, timeout=15).decode("utf-8", "ignore").strip().splitlines()
    out = []
    for line in text[1:]:
        parts = line.split(",")
        if len(parts) >= 5:
            try:
                out.append((datetime.fromisoformat(parts[0]).date(), float(parts[4])))
            except ValueError:
                continue
    if not out:
        raise ValueError("prázdná data")
    return out[-40:]


def get_closes(ysym, ssym):
    """Denní závěry (Yahoo, záloha Stooq). Vrací (closes, chyba)."""
    err = ""
    for fn, sym in ((_closes_yahoo, ysym), (_closes_stooq, ssym)):
        if not sym:
            continue
        try:
            return fn(sym), ""
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"[:80]
    return None, err


def daily_changes(before=None, dates_out=None):
    """Změna posledního (i rozběhnutého dnešního) dne proti předchozímu závěru.

    before = datum: použij jen dny před ním (ráno = včerejší konečné závěry).
    dates_out = seznam, do kterého se přidá datum posledního použitého dne.
    """
    result = []
    for group, assets in C.MARKETS:
        rows = []
        for name, ysym, ssym, kind in assets:
            closes, err = get_closes(ysym, ssym)
            if closes and before is not None:
                closes = [(d, c) for d, c in closes if d < before]
            if closes and dates_out is not None and len(closes) >= 2:
                dates_out.append(closes[-1][0])
            if not closes or len(closes) < 2:
                rows.append((name, None, err or "málo dat", kind))
                continue
            last, ref = closes[-1][1], closes[-2][1]
            if kind == "yield":
                if last > 20:
                    last, ref = last / 10, ref / 10
                rows.append((name, last, (last - ref) * 100, kind))
            else:
                rows.append((name, last, (last / ref - 1) * 100, kind))
        result.append((group, rows))
    return result


def markets_today_text(local_now):
    changes = daily_changes()
    lines = [f"📈 <b>Trhy dnes – stav k {local_now.strftime('%H:%M')}</b> <i>(USA ještě obchoduje)</i>"]
    for group, rows in changes:
        lines += ["", f"<b>{group}</b>"] + [fmt_change_row(*r) for r in rows]
    return "\n".join(lines)


def evening_value_text(local_now):
    """Večerní zpráva 💰: kolik $ zatím dnes přibylo / ubylo (průběžně, USA ještě obchoduje)."""
    title = (f"💰 <b>Kolik $ zatím dnes přibylo / ubylo – stav k {local_now.strftime('%H:%M')}</b> "
             "<i>(odhad, USA ještě obchoduje)</i>")
    return market_value_text(daily_changes(), title)


def fmt_usd_big(x):
    """Částka v $ česky: ±1,2 bil. $ / ±412 mld $ / ±850 mil. $."""
    sign = "+" if x > 0 else ("−" if x < 0 else "")
    a = abs(x)
    if a >= 1e12:
        num, unit = f"{a / 1e12:.2f}", "bil."
    elif a >= 1e10:
        num, unit = f"{a / 1e9:.0f}", "mld"
    elif a >= 1e9:
        num, unit = f"{a / 1e9:.1f}", "mld"
    else:
        num, unit = f"{a / 1e6:.0f}", "mil."
    return f"{sign}{num.replace('.', ',')} {unit} $"


def market_value_change(name, last, chg):
    """Odhad, kolik $ hodnoty dnes přibylo (+) nebo ubylo (−). None = nepočítá se."""
    cfg = getattr(C, "MARKET_VALUE", {}).get(name)
    if not cfg or last is None or chg is None:
        return None
    kind, amount = cfg[0], cfg[1]
    if kind == "cap":
        return amount * chg / 100
    if kind == "qty":
        # last = dnešní cena, ref = včerejší závěr → množství × rozdíl ceny
        return amount * last * chg / (100 + chg)
    return None


def morning_value_text(local_now):
    """Ranní zpráva 💰 za předchozí obchodní den (konečné závěry)."""
    dates = []
    changes = daily_changes(before=local_now.date(), dates_out=dates)
    if not dates:
        return None
    day = max(dates)
    title = (f"💰 <b>Kolik $ přibylo / ubylo – {CZ_DAYS[day.weekday()]} {day.day}. {day.month}.</b> "
             "<i>(odhad, konečné závěry)</i>")
    return market_value_text(changes, title)


def market_value_text(changes, title=None):
    """Blok „💰 Kolik $ přibylo / ubylo“: indexy, komodity zvlášť a dohromady."""
    cfg = getattr(C, "MARKET_VALUE", {})
    lines = [title or "💰 <b>Kolik $ dnes přibylo / ubylo</b> <i>(odhad)</i>"]
    totals = []
    for group, rows in changes:
        group_lines, total, counted = [], 0.0, 0
        for name, last, chg, _kind in rows:
            if name not in cfg:
                continue
            delta = market_value_change(name, last, chg)
            note = cfg[name][3]
            if delta is None:
                group_lines.append(f"▫️ {html.escape(name)}: <i>data nedostupná</i>")
                continue
            arrow = "🟢" if delta > 0 else ("🔴" if delta < 0 else "⚪")
            extra = f" <i>({html.escape(note)})</i>" if note else ""
            group_lines.append(f"{arrow} {html.escape(name)}: <b>{fmt_usd_big(delta)}</b>{extra}")
            if cfg[name][2]:
                total += delta
                counted += 1
        if not group_lines:
            continue
        label = group.split(" ", 1)[-1]
        lines += ["", f"<b>{group}</b>"] + group_lines
        if counted:
            lines.append(f"<b>Celkem {label.lower()}: {fmt_usd_big(total)}</b>")
            totals.append(total)
    if not totals:
        return None
    lines += ["", f"Σ <b>Dohromady: {fmt_usd_big(sum(totals))}</b>",
              "<i>Indexy = změna tržní kapitalizace (Nasdaq 100 a Dow jsou součástí S&amp;P 500, "
              "do součtu se nepočítají). Komodity = změna ceny × světové zásoby nebo roční produkce.</i>"]
    return "\n".join(lines)


def weekly_changes(local_now, weeks_back=0):
    """Vrátí [(skupina, [(název, poslední, změna, typ) | (název, None, chyba, typ)])]."""
    monday = local_now.date() - timedelta(days=local_now.weekday() + 7 * weeks_back)
    friday = monday + timedelta(days=4)
    result = []
    for group, assets in C.MARKETS:
        rows = []
        for name, ysym, ssym, kind in assets:
            closes, err = None, ""
            for fn, sym in ((_closes_yahoo, ysym), (_closes_stooq, ssym)):
                if not sym:
                    continue
                try:
                    closes = fn(sym)
                    break
                except Exception as e:  # noqa: BLE001
                    err = f"{type(e).__name__}: {e}"[:80]
            if not closes:
                rows.append((name, None, err, kind))
                continue
            upto = [(d, c) for d, c in closes if d <= friday]
            if not upto:
                rows.append((name, None, "chybí data", kind))
                continue
            last_d, last = upto[-1]
            prev = [c for d, c in closes if d < monday]
            if not prev:
                rows.append((name, None, "chybí data za minulý týden", kind))
                continue
            ref = prev[-1]
            if kind == "yield":
                if last > 20:  # některé zdroje uvádějí výnos ×10
                    last, ref = last / 10, ref / 10
                rows.append((name, last, (last - ref) * 100, kind))
            else:
                rows.append((name, last, (last / ref - 1) * 100, kind))
        result.append((group, rows))
    return result


def fmt_change_row(name, last, chg, kind):
    if last is None:
        return f"▫️ {html.escape(name)}: <i>data nedostupná</i>"
    arrow = "🟢 ▲" if chg > 0.005 else ("🔴 ▼" if chg < -0.005 else "⚪ ►")
    if kind == "yield":
        return f"{arrow} {html.escape(name)}: <b>{last:.2f} %</b> ({chg:+.0f} bp)"
    val = f"{last:,.4f}" if last < 10 else f"{last:,.2f}"
    return f"{arrow} {html.escape(name)}: <b>{val.replace(',', ' ')}</b> ({chg:+.2f} %)"


def _md_to_html(text):
    """Minimalistický převod **tučně** z AI textu do Telegram HTML."""
    t = html.escape(text)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"^#+\s*(.+)$", r"<b>\1</b>", t, flags=re.M)
    return t


def call_claude(prompt, max_tokens=1800, model=None, effort=None, timeout=90):
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        return None
    payload = {
        "model": model or getattr(C, "WEEKLY_AI_MODEL", "claude-sonnet-5-5"),
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    if effort:
        payload["output_config"] = {"effort": effort}
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=body,
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
        if data.get("stop_reason") == "refusal":
            log("Claude API: odmítnuto")
            return None
        if data.get("stop_reason") == "max_tokens":
            log(f"Claude API: odpověď useknutá na limitu {max_tokens} tokenů")
        return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip() or None
    except urllib.error.HTTPError as e:
        log(f"Claude API chyba {e.code}: {e.read().decode(errors='ignore')[:300]}")
    except Exception as e:  # noqa: BLE001
        log(f"Claude API chyba: {e}")
    return None


AI_RATE_PROMPT = """You rate financial news headlines for a trader. His markets: the US dollar (DXY, EUR/USD), \
the US indices US100/US500 (Nasdaq 100 and S&P 500, treated as one) and US30 (Dow Jones), and big US \
tech/AI/chip stocks (Nvidia, AMD, Broadcom, Micron, TSMC, Apple, Microsoft, Alphabet, Amazon, Meta, Tesla). \
Oil and other commodities interest him only marginally.

For each headline return an object with:
- "i": the headline number
- "group": which market the news moves most, one of:
  "usd" (Fed, US economic data, Treasury yields, the dollar),
  "indices" (the broad US stock market, US100/US500, US30),
  "tech" (a specific tech/AI/chip company or the AI/chip sector, incl. cyber/encryption news hitting tech),
  "oil" (crude oil, OPEC, tankers, Hormuz - unless the main effect is clearly on the dollar or US stocks),
  "commodities" (gold, silver, copper, natural gas, grains), "other".
- "asset": the single most affected asset: "USD", "US100/US500", "US30", the company name for a stock \
(e.g. "Nvidia"), otherwise in Czech ("ropa", "zlato", ...).
- "impact": integer 0-10, how much the news can move that asset.
  9-10 = rare market-wide shock (surprise Fed decision, systemic financial event, confirmed break of widely \
used encryption, war escalation hitting US markets).
  7-8 = clearly market-moving (big surprise in key US data, Fed chair signalling a policy change, major \
regulatory/legal/government action against a megacap, new major tariffs, megacap earnings surprise, \
a megacap stock moving 5%+ on news).
  Credible reports or rumours that the US government will take a stake in, ban, sanction or investigate a \
megacap company count as 7+ even if unconfirmed.
  5-6 = relevant but moderate.
  0-4 = routine news, commentary, analysis, previews, newsletters/roundups ("Morning Call", "More"), \
opinion, human-interest stories, repeats, rumours without substance.
- "dir": "bull" or "bear" - the more likely direction for "asset". Never neutral: always choose one.
- "spec": true if the headline is a rumour, unconfirmed report, question or speculation, otherwise false.
- "cz": the headline translated into natural, concise Czech (keep names and tickers).
- "repeat": true if the headline reports the same event or story as one in "Already sent" below or as an \
EARLIER headline in this list, without materially new information; otherwise false.

Return ONLY a JSON array, no other text.
"""

AI_GROUPS = {"usd", "indices", "tech", "oil", "commodities", "other"}


def ai_rate(items, model=None, chunk=25, recent=None):
    """Claude ohodnotí titulky: [{impact, dir, asset, group, spec, repeat, cz}] ve stejném pořadí.
    recent = titulky už poslané traderovi (pro rozpoznání opakování). None = AI nedostupná."""
    if not items:
        return []
    out = []
    for k in range(0, len(items), chunk):
        part = _ai_rate_chunk(items[k:k + chunk], model, recent)
        if part is None:
            return None
        out += part
    return out


def _json_objects(text):
    """Všechny celé JSON objekty {…} z textu (i z useknutého pole)."""
    dec, out, i = json.JSONDecoder(), [], text.find("{")
    while i != -1:
        try:
            obj, end = dec.raw_decode(text, i)
            if isinstance(obj, dict):
                out.append(obj)
            i = text.find("{", end)
        except ValueError:
            i = text.find("{", i + 1)
    return out


def _ai_rate_chunk(items, model=None, recent=None):
    lines = []
    for n, it in enumerate(items):
        when = fmt_time(it.get("published")) if it.get("published") else ""
        src = it.get("publisher") or it.get("source") or ""
        lines.append(f"{n}. [{src}{', ' + when if when else ''}] {it['title'][:300]}")
    sent = "\n".join(f"- {t[:200]}" for t in (recent or [])[-25:]) or "(nothing)"
    prompt = AI_RATE_PROMPT + f"\nAlready sent (last hours):\n{sent}\n\nHeadlines:\n" + "\n".join(lines)
    text = call_claude(prompt, max_tokens=min(12000, 270 * len(items) + 200),
                       model=model or getattr(C, "ALERT_AI_MODEL", "claude-haiku-5-5"))
    if not text:
        return None
    try:
        arr = json.loads(text[text.index("["):text.rindex("]") + 1])
    except (ValueError, json.JSONDecodeError) as e:
        arr = _json_objects(text)  # useknutá odpověď → vezmi aspoň celé objekty
        if not arr:
            log(f"AI hodnocení: nečitelná odpověď ({e}): {text[:200]!r}")
            return None
        log(f"AI hodnocení: neúplná odpověď, použito {len(arr)}/{len(items)} hodnocení")
    out = [None] * len(items)
    for o in arr:
        try:
            n = int(o.get("i"))
            if 0 <= n < len(items):
                d = str(o.get("dir", "")).lower()
                g = str(o.get("group", "other")).lower()
                out[n] = {
                    "impact": max(0, min(10, int(o.get("impact", 0)))),
                    # vždy bullish / bearish (neutrální odpověď se bere jako bearish = opatrnější)
                    "dir": "bull" if d.startswith("bull") else "bear",
                    "asset": str(o.get("asset", ""))[:30],
                    "group": g if g in AI_GROUPS else "other",
                    "spec": bool(o.get("spec", False)),
                    "repeat": bool(o.get("repeat", False)),
                    "cz": str(o.get("cz", "")).strip()[:400],
                }
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def ai_icon(ai):
    return "🟢" if ai and ai.get("dir") == "bull" else "🔴"


def ai_badge(ai):
    """Bullish · Nvidia · 8/10 · ❓ spekulace"""
    if not ai:
        return ""
    word = "Bullish" if ai.get("dir") == "bull" else "Bearish"
    asset = f" · {html.escape(ai['asset'])}" if ai.get("asset") else ""
    spec = " · ❓ <i>spekulace</i>" if ai.get("spec") else ""
    return f"<b>{word}</b>{asset} · <b>{ai['impact']}/10</b>{spec}"


def log_oil(st, it, ai):
    """Zprávu o ropě si zapamatuje pro sobotní výběr (WEEKLY_OIL_MAX nejdůležitějších)."""
    if not ai or ai.get("group") != "oil" or ai.get("repeat") or ai["impact"] < getattr(C, "WEEKLY_OIL_MIN", 5):
        return
    lst = st.setdefault("oil_log", [])
    if any(e["title"] == it["title"] for e in lst):
        return
    lst.append(dict(ai, t=it.get("published") or time.time(), title=it["title"],
                    pub=it.get("publisher") or "", link=it.get("link", "")))
    st["oil_log"] = [e for e in lst if time.time() - e["t"] < 9 * 86400][-300:]


def week_headlines(monday, friday):
    """Titulky top agentur za daný týden z Google News (after/before)."""
    items = []
    for q in getattr(C, "WEEKLY_NEWS_QUERIES", []):
        url = C.gnews_range(q, monday.isoformat(), (friday + timedelta(days=1)).isoformat())
        try:
            time.sleep(1.5)
            items += parse_feed(fetch(url), {"name": "Google News", "trust": 0, "google": True})
        except Exception as e:  # noqa: BLE001
            log(f"FAIL týdenní titulky: {e}")
    scored, toks = [], []
    for it in sorted(items, key=lambda x: -score_item(x, [], relevance=False)[0]):
        sc = score_item(it, [], relevance=False)[0]
        if sc < 5:
            continue
        tk = tokens(it["title"])
        if any(similarity(tk, t) >= C.DUPLICATE_SIMILARITY for t in toks):
            continue
        toks.append(tk)
        scored.append((sc, it))
    return scored[:45]


def _fmt_cal_for_ai(evs):
    out = []
    for e in evs:
        if e.get("holiday"):
            out.append(f"- {event_date(e).strftime('%a %d.%m.')} {e['country']} {e['title']} (svátek)")
        else:
            act = f", skutečnost {e['actual']}" if e.get("actual") else ""
            out.append(f"- {event_date(e).strftime('%a %d.%m.')} {e['country']} {e['title']} "
                       f"(odhad {e.get('forecast') or '-'}, předch. {e.get('previous') or '-'}{act})")
    return "\n".join(out)


def weekly_report(st, events, local_now, weeks_back=0):
    monday = local_now.date() - timedelta(days=local_now.weekday() + 7 * weeks_back)
    friday = monday + timedelta(days=4)
    next_monday = monday + timedelta(days=7)
    changes = weekly_changes(local_now, weeks_back)
    t0 = datetime.combine(monday, datetime.min.time(), TZ).timestamp()
    t1 = t0 + 7 * 86400
    news = sorted([w for w in st.get("week_log", []) if t0 <= w["t"] < t1], key=lambda w: -w.get("score", 0))
    agency = week_headlines(monday, friday)

    # Kalendář hodnoceného a příštího týdne: nejdřív forexfactory.com (má i skutečné hodnoty),
    # záloha = JSON feed aktuálního týdne
    pool = []
    for wk in (monday, next_monday):
        try:
            evs = ff_week_events(wk)
            pool += evs
            log(f"OK   ForexFactory web {wk}: {len(evs)} událostí")
        except Exception as e:  # noqa: BLE001
            log(f"FAIL ForexFactory web {wk}: {type(e).__name__}: {e}")
    keys = {e["key"] for e in pool}
    pool += [e for e in events if e["key"] not in keys]
    pool = list({e["key"]: e for e in pool}.values())
    pool.sort(key=lambda e: e["ts"])
    week_events = [e for e in pool if monday <= event_date(e) <= friday]
    next_events = [e for e in pool if next_monday <= event_date(e) <= next_monday + timedelta(days=4)]

    head = f"📊 <b>Týden {monday.day}. {monday.month}. – {friday.day}. {friday.month}. v kostce</b>"
    lines = [head]
    for group, rows in changes:
        lines += ["", f"<b>{group}</b>"] + [fmt_change_row(*r) for r in rows]

    # Podklady pro AI
    price_txt = "\n".join(
        f"{group}: " + "; ".join(
            f"{n} {('n/a' if l is None else (f'{l:.2f} % ({c:+.0f} bp)' if k == 'yield' else f'{l:.4g} ({c:+.2f} %)'))}"
            for n, l, c, k in rows)
        for group, rows in changes)
    bot_txt = "\n".join(
        f"- [{datetime.fromtimestamp(w['t'], TZ).strftime('%a %H:%M')}] {w['title']} ({w.get('pub', '')})"
        for w in news[:40]) or "(bot v tomto týdnu ještě nic nezachytil)"
    ag_txt = "\n".join(
        f"- [{datetime.fromtimestamp(it['published'], TZ).strftime('%a %d.%m.') if it.get('published') else '?'}] "
        f"{it['title']} ({it.get('publisher', '')})"
        for sc, it in agency) or "(nedostupné)"
    cal_txt = _fmt_cal_for_ai(week_events) or "(kalendář tohoto týdne není k dispozici)"
    next_txt = (_fmt_cal_for_ai(next_events) if next_events else
                "(kalendář příštího týdne zatím NENÍ k dispozici – netvrď, že žádné události nebudou; "
                "zmiň jen obecně, co je dobré sledovat)")

    prompt = (
        "Jsi zkušený makro/FX analytik. Napiš česky stručné týdenní shrnutí trhů pro tradera, "
        "který sleduje dolar, indexy a komodity. Vycházej z týdenních změn cen, ze zpráv a z kalendáře níže. "
        "Pro každou skupinu (💵 Dolar, 📈 Indexy, 🛢 Komodity) napiš 2–4 věty: co se pohnulo, které konkrétní "
        "zprávy nebo data (např. CPI, PPI, Fed) to nejspíš způsobily – u dat uveď skutečnost vs. odhad, pokud ji "
        "zprávy obsahují – a co to znamená pro dané aktivum (mechanismus, např. vyšší inflace → jestřábí Fed → "
        "vyšší výnosy → silnější dolar). Pak 1–3 věty 'Na co si dát pozor příští týden'. Opírej se jen o uvedené "
        "zprávy a data; když souvislost není jasná, napiš to. Žádné investiční doporučení. Formát: nadpis "
        "skupiny na samostatném řádku tučně (**…**), pak text. Max. ~2000 znaků.\n\n"
        f"TÝDENNÍ ZMĚNY (pátek vs. předchozí pátek):\n{price_txt}\n\n"
        f"ČERVENÉ UDÁLOSTI HODNOCENÉHO TÝDNE:\n{cal_txt}\n\n"
        f"ZPRÁVY, KTERÉ BOT POSLAL BĚHEM TÝDNE (squawk, často s výsledky dat):\n{bot_txt}\n\n"
        f"TITULKY TOP AGENTUR ZA TÝDEN (Reuters, Bloomberg, WSJ, FT, CNBC, AP):\n{ag_txt}\n\n"
        f"ČERVENÉ UDÁLOSTI PŘÍŠTÍHO TÝDNE:\n{next_txt}\n"
    )
    ai = call_claude(prompt)
    if ai:
        lines += ["", "🧠 <b>Co za tím bylo</b>", _md_to_html(ai)]
    else:
        lines += ["", "📰 <b>Hlavní zprávy týdne</b>"]
        pool_news = [{"title": w["title"], "cz": w.get("cz"), "link": w.get("link", ""),
                      "tags": w.get("tags", [])} for w in news]
        pool_news += [{"title": it["title"], "cz": None, "link": it.get("link", ""),
                       "tags": asset_tags(it["title"])} for sc, it in agency]
        any_news = False
        for group, _ in changes:
            emoji = group.split(" ", 1)[0]
            items = [w for w in pool_news if any(tg.split(" ", 1)[0] == emoji for tg in w.get("tags", []))][:3]
            if items:
                any_news = True
                lines.append(f"<b>{group}</b>")
                for w in items:
                    lnk = html.escape(w.get("link", ""), quote=True)
                    txt = html.escape(w.get("cz") or translate(w["title"]))
                    lines.append(f'• <a href="{lnk}">{txt}</a>' if lnk else f"• {txt}")
        if not any_news:
            lines.append("Žádné zaznamenané zprávy.")
        if not os.environ.get("ANTHROPIC_API_KEY"):
            lines.append("\n<i>Tip: s API klíčem Claude (ANTHROPIC_API_KEY v GitHub Secrets) sem přibude "
                         "vysvětlení, co zprávy znamenaly pro jednotlivá aktiva.</i>")
    lines.append("\n<i>Není investiční doporučení.</i>")
    return "\n".join(lines)


def weekly_due(st, local_now):
    if not getattr(C, "WEEKLY_REPORT", False):
        return False, ""
    key = f"{local_now.isocalendar()[0]}-W{local_now.isocalendar()[1]}"
    return (local_now.weekday() == C.WEEKLY_REPORT_WEEKDAY and local_now.hour >= C.WEEKLY_REPORT_HOUR
            and st.get("weekly_key") != key), key


# ---------------------------------------------------------------------------
# Příkazy z Telegramu (/dnes, /zitra, /tyden, /minuly, /top, /stav)
# ---------------------------------------------------------------------------
COMMANDS = [
    ("dnes", "Dnešní červené události a svátky"),
    ("zitra", "Zítřejší červené události a svátky"),
    ("tyden", "Souhrn tohoto týdne (ceny + komentář)"),
    ("minuly", "Souhrn minulého týdne"),
    ("top", "Nejdůležitější headliny posledních hodin"),
    ("stav", "Stav zdrojů bota"),
    ("pomoc", "Seznam příkazů"),
]


def help_text():
    lines = ["🤖 <b>Příkazy</b> (odpověď do ~5 min):"]
    lines += [f"/{c} – {d}" for c, d in COMMANDS]
    return "\n".join(lines)


def health_text(st):
    lines = ["<b>Zdroje:</b>"]
    for name, h in st["health"].items():
        if h.get("fails"):
            lines.append(f"❌ {html.escape(name)} – <code>{html.escape(h.get('error', ''))}</code>")
        else:
            lines.append(f"✅ {html.escape(name)} – {h.get('count', 0)} položek")
    return "\n".join(lines)


def top_text(items, limit=10):
    t = time.time()
    fresh = [it for it in items if not it.get("published") or t - it["published"] <= C.MAX_AGE_HOURS * 3600]
    scored = sorted(((score_item(it, [])[0], it) for it in fresh), key=lambda x: -x[0])
    uniq, toks = [], []
    for sc, it in scored:
        tk = tokens(it["title"])
        if any(similarity(tk, t) >= C.DUPLICATE_SIMILARITY for t in toks):
            continue
        toks.append(tk)
        uniq.append((sc, it))
        if len(uniq) >= limit:
            break
    lines = [f"<b>Top headliny za posledních {C.MAX_AGE_HOURS} h</b> (práh {C.SCORE_THRESHOLD}):"]
    for sc, it in uniq:
        mark = "✅" if sc >= C.SCORE_THRESHOLD else "▫️"
        title = _short(it["title"], 250) if it.get("trump") else it["title"]
        shown = translate(title)
        if it.get("trump"):
            shown = "Trump: " + shown
        lnk = html.escape(it.get("link", ""), quote=True)
        txt = f'<a href="{lnk}">{html.escape(shown)}</a>' if lnk else html.escape(shown)
        lines.append(f"{mark} [{sc if sc < 99 else 'MAX'}] {txt} <i>({html.escape(it['publisher'])})</i>")
    if not uniq:
        lines.append("— nic čerstvého —")
    return "\n".join(lines)


def handle_commands(st, tg, events, items, local_now):
    # Jednou zaregistruj menu příkazů v Telegramu
    if st.get("commands_v") != 1:
        if tg.api("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in COMMANDS]}) is not None:
            st["commands_v"] = 1
    updates = tg.api("getUpdates", {"offset": st.get("tg_offset", 0), "timeout": 0,
                                    "allowed_updates": ["message"]}) or []
    for u in updates:
        st["tg_offset"] = max(st.get("tg_offset", 0), u.get("update_id", 0) + 1)
        msg = u.get("message") or {}
        if str((msg.get("chat") or {}).get("id")) != str(tg.chat):
            continue  # odpovídáme jen tobě
        text = (msg.get("text") or "").strip()
        if not text:
            continue
        cmd = text.split()[0].lower().lstrip("/").split("@")[0]
        cmd = {"kalendar": "dnes", "kalendář": "dnes", "zítra": "zitra", "týden": "tyden", "minulý": "minuly",
               "help": "pomoc", "start": "pomoc"}.get(cmd, cmd)
        log(f"CMD  {cmd}")
        if cmd == "dnes":
            tg.send(day_summary(with_actuals(daily_only(events), local_now), local_now.date(), "dnes"))
        elif cmd == "zitra":
            tg.send(day_summary(daily_only(events), local_now.date() + timedelta(days=1), "zítra"))
        elif cmd == "tyden":
            tg.send("⏳ Připravuji souhrn tohoto týdne…")
            tg.send(weekly_report(st, events, local_now, 0))
        elif cmd == "minuly":
            tg.send("⏳ Připravuji souhrn minulého týdne…")
            tg.send(weekly_report(st, events, local_now, 1))
        elif cmd == "top":
            tg.send(top_text(items))
        elif cmd == "stav":
            tg.send(health_text(st))
        else:
            tg.send(("Tomu nerozumím. " if cmd != "pomoc" else "") + help_text())


# ---------------------------------------------------------------------------
# Hlavní běh
# ---------------------------------------------------------------------------
def select_alerts(st, items, active_events):
    t = time.time()
    recent_sent = [set(s["tok"]) for s in st["sent"] if t - s["t"] < C.DUPLICATE_WINDOW_HOURS * 3600]
    picked, picked_tok, seen_links = [], [], set()
    scored_all = []
    for it in items:
        if it["id"] in st["seen"]:
            continue
        st["seen"][it["id"]] = t
        if it.get("published") and t - it["published"] > C.MAX_AGE_HOURS * 3600:
            continue
        score, reasons = score_item(it, active_events)
        scored_all.append((score, it, reasons))
    scored_all.sort(key=lambda x: -x[0])
    midnight = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    sent_today = sum(1 for s_ in st["sent"] if s_["t"] >= midnight)
    cap = getattr(C, "DAILY_SOFT_CAP", None)
    # AI filtr: kandidáty podle pravidel ohodnotí Claude, projdou jen ty nejdůležitější
    use_ai = False
    cands = [x for x in scored_all if x[0] >= C.SCORE_THRESHOLD and x[0] < 99][:15]
    if getattr(C, "ALERT_AI", False) and cands:
        recent = [x.get("title", "") for x in st["sent"] if t - x["t"] < 12 * 3600 and x.get("title")]
        rated = ai_rate([it for _s, it, _r in cands], recent=recent)
        if rated is not None:
            use_ai = True
            for (_s, it, _r), ai in zip(cands, rated):
                it["ai"] = ai
                log_oil(st, it, ai)
                log(f"AI   [{ai['impact'] if ai else '?'}/10 {ai['group'] if ai else ''}] {it['title']}")
        else:
            log("AI hodnocení nedostupné – používám přísnější práh pravidel")
    for score, it, reasons in scored_all:
        over_cap = bool(cap and sent_today + len(picked) >= cap)
        # bez AI hodnocení (výpadek nebo useknutá odpověď) → přísnější pravidla níže
        if score < 99 and use_ai and it.get("ai"):
            need = getattr(C, "ALERT_AI_MIN_AFTER_CAP" if over_cap else "ALERT_AI_MIN", 7)
            if score < C.SCORE_THRESHOLD or it["ai"]["impact"] < need:
                continue
            if it["ai"]["group"] not in getattr(C, "DAILY_GROUPS", AI_GROUPS):
                log(f"MIMO [{it['ai']['group']}] {it['title']}")
                continue
            if it["ai"].get("repeat"):
                log(f"OPAK {it['title']}")
                continue
        elif score < 99:
            if FALLBACK_SKIP_RE and FALLBACK_SKIP_RE.search(it["title"]) and not (
                    FALLBACK_KEEP_RE and FALLBACK_KEEP_RE.search(it["title"])):
                continue
            limit = getattr(C, "ALERT_FALLBACK_THRESHOLD", C.SCORE_THRESHOLD) if getattr(C, "ALERT_AI", False) \
                else C.SCORE_THRESHOLD
            if over_cap:
                limit = max(limit, getattr(C, "SCORE_THRESHOLD_AFTER_CAP", limit))
            if score < limit:
                continue
        tok = tokens(it["title"])
        if it.get("link") and it["link"] in seen_links:
            continue
        if any(similarity(tok, s) >= C.DUPLICATE_SIMILARITY for s in recent_sent + picked_tok):
            log(f"DUP  {it['title']}")
            continue
        topic = next((tc for tc in TOPICS_RE if tc[1].search(it["title"])), None)
        if topic and score < 99:
            name, _, hours = topic
            if t - st["topic_sent"].get(name, 0) < hours * 3600:
                log(f"TOPIC [{name}] {it['title']}")
                continue
            st["topic_sent"][name] = t
        picked.append((score, it))
        picked_tok.append(tok)
        seen_links.add(it.get("link"))
        log(f"SEND [{score}] {it['title']}  {reasons}")
    return picked


def gnews_window(start, end, split=True):
    """Titulky top agentur z Google News, které vyšly v okně start–end (místní čas)."""
    items, fails = [], 0
    for src in C.SOURCES:
        if not src.get("query"):
            continue
        # Google vrací max. 100 výsledků za dotaz (z celého týdne) → každý výraz z „(A OR B …)“ zvlášť
        terms = [x.strip() for x in src["query"].strip("()").split(" OR ") if x.strip()]
        # dotazy: (výraz, od, do) – u delších oken celý dotaz zvlášť po dnech, ať je pokrytí lepší
        days = [start.date() + timedelta(days=k) for k in range((end.date() - start.date()).days + 1)]
        queries = [(src["query"], d, d + timedelta(days=1)) for d in days] if len(days) > 1 else \
            [(src["query"], start.date(), end.date() + timedelta(days=1))]
        if split and src.get("split", True) and len(terms) > 1:
            queries += [(t_, start.date(), end.date() + timedelta(days=1)) for t_ in terms]
        for term, d0, d1 in queries:
            url = C.gnews_range(term, d0.isoformat(), d1.isoformat(), all_sites=src.get("all_sites", False))
            try:
                time.sleep(1.2)
                items += parse_feed(fetch(url), src)
            except Exception as e:  # noqa: BLE001
                fails += 1
                log(f"FAIL Google News {src['name']} {term}: {e}")
    t0, t1 = start.timestamp(), end.timestamp()
    out, seen = [], set()
    for it in items:
        key = it.get("link") or it["title"]
        if it.get("published") and t0 <= it["published"] < t1 and key not in seen:
            seen.add(key)
            out.append(it)
    if fails and not out:
        raise RuntimeError(f"Google News: {fails} dotazů selhalo")
    return out


def day_digest_text(local_now):
    """Souhrn zpráv dne po kategoriích (DAY_DIGEST_CATEGORIES), nejdůležitější podle skóre."""
    start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    items = gnews_window(start, local_now)
    cats = [(label, re.compile(pat, FLAGS_I), n) for label, pat, n in getattr(C, "DAY_DIGEST_CATEGORIES", [])]
    min_score = getattr(C, "DAY_DIGEST_MIN_SCORE", 5)
    buckets = {label: [] for label, _r, _n in cats}
    toks, per_company = [], {}
    max_company = getattr(C, "DAY_DIGEST_PER_COMPANY", 99)
    for it in sorted(items, key=lambda x: -score_item(x, [], relevance=False)[0]):
        score = score_item(it, [], relevance=False)[0]
        if score < min_score:
            break
        cat = next(((label, n) for label, r, n in cats if r.search(it["title"])), None)
        if not cat or len(buckets[cat[0]]) >= cat[1]:
            continue
        company = next((n for n, r in COMPANIES_RE if r.search(it["title"])), None)
        if company and per_company.get(company, 0) >= max_company:
            continue
        tk = tokens(it["title"])
        if any(similarity(tk, t) >= C.DUPLICATE_SIMILARITY for t in toks):
            continue
        toks.append(tk)
        if company:
            per_company[company] = per_company.get(company, 0) + 1
        buckets[cat[0]].append(it)
    if not any(buckets.values()):
        return None
    lines = [f"🗞 <b>Souhrn zpráv – {CZ_DAYS[local_now.weekday()]} {local_now.day}. {local_now.month}.</b>"]
    for label, _r, _n in cats:
        if not buckets[label]:
            continue
        lines += ["", f"<b>{label}</b>"]
        for it in sorted(buckets[label], key=lambda x: x["published"]):
            shown, _orig = display_title(it)
            pub = html.escape(it.get("publisher") or it.get("source") or "")
            if it.get("link"):
                pub = f'<a href="{html.escape(it["link"], quote=True)}">{pub or "odkaz"}</a>'
            lines.append(f"• <i>{fmt_time(it['published'])}</i> {html.escape(shown)} — {pub}")
    return "\n".join(lines)


def _bull_bear_lines(entries, max_side):
    """Řádky souhrnu: 🟢 Bullish / 🔴 Bearish, seřazené podle síly (impact)."""
    lines = []
    for side, icon, word in (("bull", "🟢", "Bullish"), ("bear", "🔴", "Bearish")):
        rows = sorted((e for e in entries if e["dir"] == side), key=lambda e: (-e["impact"], e["t"]))[:max_side]
        if not rows:
            continue
        lines += ["", f"{icon} <b>{word}</b>"]
        for e in rows:
            src = html.escape(e.get("pub") or "")
            if e.get("link"):
                src = f'<a href="{html.escape(e["link"], quote=True)}">{src or "odkaz"}</a>'
            asset = f"{html.escape(e['asset'])} · " if e.get("asset") else ""
            spec = "❓ " if e.get("spec") else ""
            lines.append(f"• <b>{e['impact']}/10</b> · {asset}{spec}{html.escape(e['cz'])} — {src}")
    return lines


def day_digest_ai(st, local_now):
    """Souhrn dne s AI: 🟢 bullish / 🔴 bearish zprávy s hodnocením 0–10. None = AI nedostupná."""
    start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    items = gnews_window(start, local_now)
    # + zprávy, které dnes bot poslal (i ze squawků FinancialJuice, které Google nemá)
    for w in st.get("week_log", []):
        if w["t"] >= start.timestamp():
            items.append({"title": w["title"], "publisher": w.get("pub", ""), "link": w.get("link", ""),
                          "published": w["t"]})
    min_score = getattr(C, "DAY_DIGEST_MIN_SCORE", 5)
    cands, toks = [], []
    for it in sorted(items, key=lambda x: -score_item(x, [], relevance=False)[0]):
        if score_item(it, [], relevance=False)[0] < min_score:
            break
        tk = tokens(it["title"])
        if any(similarity(tk, t) >= C.DUPLICATE_SIMILARITY for t in toks):
            continue
        toks.append(tk)
        cands.append(it)
        if len(cands) >= getattr(C, "DAY_DIGEST_CANDIDATES", 45):
            break
    if not cands:
        return None
    rated = ai_rate(cands, model=getattr(C, "DIGEST_AI_MODEL", None))
    if rated is None:
        return None
    entries = []
    for it, ai in zip(cands, rated):
        log_oil(st, it, ai)
        if (ai and ai["group"] in getattr(C, "DAILY_GROUPS", AI_GROUPS)
                and ai["impact"] >= getattr(C, "DAY_DIGEST_AI_MIN", 5) and ai["cz"]):
            entries.append(dict(ai, t=it.get("published") or 0, pub=it.get("publisher") or "",
                                link=it.get("link", ""), title=it["title"]))
    # do týdenního souhrnu
    log_ = st.setdefault("digest_log", [])
    log_ += [e for e in entries if e["title"] not in {x["title"] for x in log_}]
    st["digest_log"] = [e for e in log_ if time.time() - e["t"] < 9 * 86400][-400:]
    if not entries:
        return f"🗞 <b>Souhrn dne – {CZ_DAYS[local_now.weekday()]} {local_now.day}. {local_now.month}.</b>\nDnes žádné výrazné zprávy."
    head = (f"🗞 <b>Souhrn dne – {CZ_DAYS[local_now.weekday()]} {local_now.day}. {local_now.month}.</b> "
            "<i>(síla dopadu 0–10)</i>")
    return "\n".join([head] + _bull_bear_lines(entries, getattr(C, "DAY_DIGEST_MAX_PER_SIDE", 7)))


def day_digest(st, local_now):
    if getattr(C, "DAY_DIGEST_AI", False):
        try:
            msg = day_digest_ai(st, local_now)
            if msg:
                return msg
            log("Souhrn dne: AI nedostupná – posílám souhrn po kategoriích")
        except Exception as e:  # noqa: BLE001
            log(f"Souhrn dne s AI selhal ({e}) – posílám souhrn po kategoriích")
    return day_digest_text(local_now)


def oil_week_lines(entries):
    """🛢 Ropa – max. WEEKLY_OIL_MAX nejdůležitějších zpráv týdne (bez duplicit)."""
    best, toks = [], []
    for e in sorted(entries, key=lambda e: (-e["impact"], e["t"])):
        tk = tokens(e["title"])
        if any(similarity(tk, t) >= C.DUPLICATE_SIMILARITY for t in toks):
            continue
        toks.append(tk)
        best.append(e)
        if len(best) >= getattr(C, "WEEKLY_OIL_MAX", 3):
            break
    if not best:
        return []
    lines = ["", "🛢 <b>Ropa – nejdůležitější zprávy týdne</b>"]
    for e in sorted(best, key=lambda e: e["t"]):
        src = html.escape(e.get("pub") or "")
        if e.get("link"):
            src = f'<a href="{html.escape(e["link"], quote=True)}">{src or "odkaz"}</a>'
        day = datetime.fromtimestamp(e["t"], TZ)
        spec = "❓ " if e.get("spec") else ""
        lines.append(f"{ai_icon(e)} <b>{e['impact']}/10</b> · <i>{CZ_DAYS[day.weekday()][:2]} {day.day}. {day.month}.</i> "
                     f"{spec}{html.escape(e['cz'])} — {src}")
    return lines


def week_digest_text(st, local_now):
    """Týdenní souhrn novinek z denních souhrnů (po–pá aktuálního týdne) + ropa (max. 3 zprávy)."""
    monday = (local_now - timedelta(days=local_now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    groups = getattr(C, "DAILY_GROUPS", AI_GROUPS)
    entries = [e for e in st.get("digest_log", []) if e["t"] >= monday.timestamp() and e.get("group", "usd") in groups]
    oil = [e for e in st.get("oil_log", []) if e["t"] >= monday.timestamp()]
    bias = bias_week_line(st, monday)
    if not entries and not oil and not bias:
        return None
    friday = monday + timedelta(days=4)
    head = (f"🗞 <b>Novinky týdne {monday.day}. {monday.month}.–{friday.day}. {friday.month}.</b> "
            "<i>(nejsilnější zprávy z denních souhrnů, síla 0–10)</i>")
    return "\n".join([head] + _bull_bear_lines(entries, getattr(C, "WEEK_DIGEST_MAX_PER_SIDE", 8))
                     + oil_week_lines(oil) + bias)


# ---------------------------------------------------------------------------
# 🧭 Ranní bias pro indexy (US100/US500, US30)
# ---------------------------------------------------------------------------
NY_TZ = ZoneInfo("America/New_York")

BIAS_PROMPT = """You are a pre-market analyst for a day trader of US index CFDs: US100/US500 (Nasdaq 100 and \
S&P 500, traded as one) and US30 (Dow Jones). His positions usually last 4-10 hours within the US session. \
It is {now} Central European time, before the US cash open (15:30 CET).
{mode}
Decide the more likely direction of each index for TODAY, measured from now until the US close (22:00 CET), \
and how strong your conviction is. Use ONLY the data below:
1. Index futures since yesterday's US cash close (the gap that is already priced in).
2. Asia and Europe today, the dollar and other markets since the US close; latest yields and VIX.
3. Big US tech stocks after hours / premarket vs yesterday's close (earnings / news reactions).
4. News headlines in the given window.
5. Today's scheduled US events (with actual results if already released) - they can reverse the direction.
6. Trend context (price vs 20/50-day averages, last 5 days).

Rules:
- "dir" is always "bull" or "bear", never neutral.
- "score" 0-10 = conviction. 1-3 = weak or mixed signals, 4-6 = moderate, 7-8 = strong and aligned signals, \
9-10 = rare overwhelming situation (major shock). Do not exaggerate - most days are 3-6.
- A gap that already happened is not by itself a reason for continuation; judge whether the news supports \
follow-through or a fade.
- US30 can differ from US100/US500 (chip/AI news moves US100 much more; rotation into value stocks).
- Base every reason on the concrete numbers or headlines given. Do not invent facts.

Return ONLY a JSON object:
{{"us100": {{"dir": "bull", "score": 5}},
 "us30": {{"dir": "bear", "score": 3}},
 "reasons": ["3-5 short bullet points in Czech, each with a concrete number or headline"],
 "risk": "one short Czech sentence: the main risk that could flip the bias today (with CET time if scheduled)"}}

DATA
{data}
"""

BIAS_MODE_MORNING = "This is the MORNING bias (sent at 08:00 CET).\n"
BIAS_MODE_UPDATE = """This is the PRE-OPEN UPDATE, 15 minutes before the US cash open. This morning's bias was:
{morning}
Re-evaluate from scratch for the session from now until the 22:00 close. Keep the morning call if the new \
data support it, change the score or direction if they do not. In "reasons" focus on what CHANGED since the \
morning: released data (actual vs forecast), premarket moves, futures since the morning, new headlines.
"""


BIAS_JSON_RULE = ("\nInside JSON strings never use the double-quote character; for quotes use „…“ or single quotes. "
                  "Output must be valid JSON.\n")


def ai_json(prompt, max_tokens=1200, model=None):
    """Claude → JSON objekt. Při nečitelné odpovědi jednou zopakuje s upozorněním. None = AI nedostupná."""
    for attempt in range(2):
        raw = call_claude(prompt + BIAS_JSON_RULE, max_tokens=max_tokens, model=model)
        if not raw:
            return None
        try:
            obj = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
            if isinstance(obj, dict):
                return obj
        except ValueError as e:
            log(f"AI: nečitelná odpověď (pokus {attempt + 1}: {e}): {raw[:160]!r}")
        prompt += ("\n\nYOUR PREVIOUS ANSWER WAS NOT VALID JSON:\n" + raw[:3000]
                   + "\n\nReturn the same content again as strictly valid JSON only.")
    return None


def _yahoo_chart(symbol, rng, interval, prepost=False):
    """[(ts, close)] + meta z Yahoo grafu."""
    q = f"range={rng}&interval={interval}" + ("&includePrePost=true" if prepost else "")
    url = f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?{q}"
    res = json.loads(fetch(url, timeout=15))["chart"]["result"][0]
    ts = res.get("timestamp") or []
    closes = res["indicators"]["quote"][0].get("close") or []
    bars = [(t, c) for t, c in zip(ts, closes) if c is not None]
    if not bars:
        raise ValueError("prázdná data")
    return bars, res.get("meta", {})


def last_us_close(when):
    """Čas poslední uzavírky US trhu (16:00 New York) před okamžikem when."""
    d = when.astimezone(NY_TZ)
    for k in range(8):
        day = (d - timedelta(days=k)).date()
        close = datetime(day.year, day.month, day.day, 16, 0, tzinfo=NY_TZ)
        if day.weekday() < 5 and close <= d:
            return close
    return d - timedelta(days=1)


def since_close(symbol, close_ts):
    """Cena teď vs. cena při US uzavírce. {last, chg (%), age (h od posledního obchodu)}."""
    bars, _ = _yahoo_chart(symbol, "5d", "15m")
    ref = [c for t, c in bars if t < close_ts]  # svíčka 15:45–16:00 → její close = cena v 16:00
    last_t, last = bars[-1]
    out = {"last": last, "chg": None, "age": (time.time() - last_t) / 3600}
    if ref and last_t >= close_ts:
        out["chg"] = (last / ref[-1] - 1) * 100
    return out


def _pct(x, digits=1):
    if x is None:
        return "—"
    s = f"{x:+.{digits}f}".replace("-", "−").replace(".", ",")
    return f"{s} %"


def _num_cz(x, digits=2):
    return f"{x:,.{digits}f}".replace(",", " ").replace(".", ",")


def bias_market_data(local_now, update=False, morning_ref=None):
    """Tržní data pro bias: (řádky pro AI, řádky pro Telegram, ceny futures, změny futures, stáří futures v h).
    update=True: aktualizace před otevřením (Evropa, premarket, futures od rána)."""
    close = last_us_close(local_now)
    close_ts = close.timestamp()
    ai, tg = [], []
    fut_prices, fut_chg, fut_age = {}, {}, None

    rows = []
    for name, sym in getattr(C, "MORNING_BIAS_FUTURES", []):
        try:
            d = since_close(sym, close_ts)
            fut_prices[sym] = d["last"]
            fut_chg[sym] = d["chg"]
            fut_age = d["age"] if fut_age is None else min(fut_age, d["age"])
            ref = (morning_ref or {}).get(sym)
            rows.append((name, d["chg"], (d["last"] / ref - 1) * 100 if ref else None))
        except Exception as e:  # noqa: BLE001
            log(f"Bias {sym}: {e}")
    if rows:
        ai.append("Index futures since yesterday's US close: " + ", ".join(f"{n} {_pct(c, 2)}" for n, c, _m in rows))
        tg.append("<b>Futures od uzavírky:</b> " + " · ".join(f"{n} {_pct(c)}" for n, c, _m in rows))
        if any(m is not None for _n, _c, m in rows):
            ai.append("Index futures since this morning's bias (08:00): "
                      + ", ".join(f"{n} {_pct(m, 2)}" for n, _c, m in rows if m is not None))
            tg.append("<b>Futures od rána:</b> " + " · ".join(f"{n} {_pct(m)}" for n, _c, m in rows if m is not None))

    rows = []
    for name, sym in getattr(C, "MORNING_BIAS_OVERNIGHT", []):
        try:
            rows.append((name, since_close(sym, close_ts)["chg"]))
        except Exception as e:  # noqa: BLE001
            log(f"Bias {sym}: {e}")
    if rows:
        ai.append("Since US close: " + ", ".join(f"{n} {_pct(c, 2)}" for n, c in rows))
        tg.append(f"<b>{'Od uzavírky' if update else 'Přes noc'}:</b> " + " · ".join(f"{n} {_pct(c)}" for n, c in rows))

    regions = [("Asia", "Asie", getattr(C, "MORNING_BIAS_ASIA", []))]
    if update:
        regions.append(("Europe", "Evropa", getattr(C, "BIAS_UPDATE_EUROPE", [])))
    for label_en, label_cz, syms in regions:
        rows = []
        for name, sym in syms:
            try:
                bars, _ = _yahoo_chart(sym, "5d", "1d")
                if len(bars) >= 2 and datetime.fromtimestamp(bars[-1][0], TZ).date() == local_now.date():
                    rows.append((name, (bars[-1][1] / bars[-2][1] - 1) * 100))
                else:
                    rows.append((name, None))
            except Exception as e:  # noqa: BLE001
                log(f"Bias {sym}: {e}")
        if rows:
            ai.append(f"{label_en} today (vs previous close, may be still trading): "
                      + ", ".join(f"{n} {_pct(c, 2) if c is not None else 'closed'}" for n, c in rows))
            tg.append(f"<b>{label_cz}:</b> " + " · ".join(f"{n} {_pct(c) if c is not None else 'zavřeno'}" for n, c in rows))

    rows = []
    for name, sym, kind in getattr(C, "MORNING_BIAS_DAILY", []):
        try:
            bars, _ = _yahoo_chart(sym, "5d", "1d")
            last, prev = bars[-1][1], bars[-2][1]
            if kind == "yield":
                rows.append((f"{name} {_num_cz(last)} %", f"{(last - prev) * 100:+.0f} bp".replace("-", "−")))
            else:
                rows.append((f"{name} {_num_cz(last, 1)}", _pct((last / prev - 1) * 100)))
        except Exception as e:  # noqa: BLE001
            log(f"Bias {sym}: {e}")
    if rows:
        ai.append("Latest quote (change vs previous close): " + ", ".join(f"{a} ({b})" for a, b in rows))
        tg.append(f"<b>{'Výnosy / VIX' if update else 'Včera'}:</b> " + " · ".join(f"{a} ({b})" for a, b in rows))

    rows = []
    for name, sym in getattr(C, "MORNING_BIAS_TREND", []):
        try:
            bars, _ = _yahoo_chart(sym, "6mo", "1d")
            cl = [c for _t, c in bars]
            if len(cl) < 50:
                continue
            last = cl[-1]
            ma20, ma50 = sum(cl[-20:]) / 20, sum(cl[-50:]) / 50
            rows.append(f"{name} {last:.0f}: {'above' if last > ma20 else 'below'} 20d avg ({ma20:.0f}), "
                        f"{'above' if last > ma50 else 'below'} 50d avg ({ma50:.0f}), "
                        f"last 5 days {_pct((last / cl[-6] - 1) * 100, 2)}, yesterday {_pct((last / cl[-2] - 1) * 100, 2)}")
        except Exception as e:  # noqa: BLE001
            log(f"Bias {sym}: {e}")
    if rows:
        ai.append("Trend (cash index closes): " + "; ".join(rows))

    rows = []
    for name, sym in getattr(C, "MORNING_BIAS_STOCKS", []):
        try:
            bars, meta = _yahoo_chart(sym, "2d", "15m", prepost=True)
            reg = meta.get("regularMarketPrice")
            if reg:
                rows.append((name, (bars[-1][1] / reg - 1) * 100))
        except Exception as e:  # noqa: BLE001
            log(f"Bias {sym}: {e}")
    if rows:
        what = "premarket" if update else "after hours"
        ai.append(f"Big tech {what} vs yesterday's close: " + ", ".join(f"{n} {_pct(c, 2)}" for n, c in rows))
        big = [(n, c) for n, c in rows if abs(c) >= getattr(C, "MORNING_BIAS_AH_MIN", 1.5)]
        if big:
            tg.append(f"<b>{'Premarket' if update else 'After-hours'}:</b> "
                      + " · ".join(f"{n} {_pct(c)}" for n, c in sorted(big, key=lambda x: -abs(x[1]))))
    return ai, tg, fut_prices, fut_chg, fut_age


_BIAS_POOL = {}  # titulky z Google News pro bias – sdílené indexy a zlatem v jednom běhu


def bias_news(st, items, local_now, start=None, pattern=None, limit=None):
    """Nejdůležitější titulky od start (výchozí: včerejší US uzavírka) – Google News + squawky + poslané zprávy.
    pattern = jen titulky odpovídající regexu (např. zlato)."""
    start = start or last_us_close(local_now).astimezone(TZ)
    key = int(start.timestamp()) // 60
    if key not in _BIAS_POOL:
        try:
            _BIAS_POOL[key] = gnews_window(start, local_now, split=False)
        except Exception as e:  # noqa: BLE001
            log(f"Bias: Google News selhal: {e}")
            _BIAS_POOL[key] = []
    pool = list(_BIAS_POOL[key])
    pool += [it for it in items or [] if (it.get("published") or 0) >= start.timestamp()]
    for w in st.get("week_log", []):
        if w["t"] >= start.timestamp():
            pool.append({"title": w["title"], "publisher": w.get("pub", ""), "published": w["t"]})
    pool = [it for it in pool if (it.get("published") or 0) >= start.timestamp()
            and (pattern is None or pattern.search(it["title"]))]
    min_score = 0 if pattern is not None else getattr(C, "DAY_DIGEST_MIN_SCORE", 5)
    limit = limit or getattr(C, "MORNING_BIAS_NEWS_MAX", 40)
    out, toks = [], []
    for it in sorted(pool, key=lambda x: -score_item(x, [], relevance=False)[0]):
        if score_item(it, [], relevance=False)[0] < min_score:
            break
        tk = tokens(it["title"])
        if any(similarity(tk, t) >= C.DUPLICATE_SIMILARITY for t in toks):
            continue
        toks.append(tk)
        out.append(it)
        if len(out) >= limit:
            break
    return sorted(out, key=lambda x: x.get("published") or 0)


def _bias_side(v):
    try:
        score = max(0, min(10, int(round(float(v.get("score", 0))))))
    except (TypeError, ValueError):
        score = 0
    return {"dir": "bull" if str(v.get("dir", "")).lower().startswith("bull") else "bear", "score": score}


def bias_strength(score):
    """Slovní síla biasu: 0–3 slabý, 4–6 střední, 7–8 silný, 9–10 výjimečný."""
    return "slabý" if score <= 3 else "střední" if score <= 6 else "silný" if score <= 8 else "výjimečný"


def _side_word(side):
    return ("🟢", "Bullish") if side["dir"] == "bull" else ("🔴", "Bearish")


def _bias_line(label, side, before=None):
    icon, word = _side_word(side)
    line = f"{icon} <b>{label}: {word} {side['score']}/10</b> <i>({bias_strength(side['score'])})</i>"
    if before:
        if before["dir"] != side["dir"]:
            line += f" · ↩️ <b>otočeno</b>, ráno {_side_word(before)[1]} {before['score']}/10"
        elif before["score"] != side["score"]:
            arrow = "⬆️" if side["score"] > before["score"] else "⬇️"
            line += f" · {arrow} ráno {before['score']}/10"
        else:
            line += " · = beze změny"
    return line


def _today_bias(st, local_now):
    return next((b for b in st.get("bias_log", []) if b["date"] == local_now.date().isoformat()), None)


def morning_bias(st, items, all_events, local_now, record=True, update=False):
    """🧭 Ranní bias (update=False) nebo aktualizace před otevřením (update=True).
    Vrací text zprávy, nebo None (US trh zavřený)."""
    today = local_now.date()
    entry = _today_bias(st, local_now)
    morning = entry if (update and entry and entry.get("us100")) else None
    ai_lines, tg_lines, fut_prices, fut_chg, fut_age = bias_market_data(
        local_now, update=update, morning_ref=(morning or {}).get("ref"))
    if not fut_prices:
        raise RuntimeError("chybí data futures")
    if fut_age is not None and fut_age > 4:
        log(f"Bias: futures se neobchodují ({fut_age:.1f} h) – trh zavřený, bias neposílám")
        return None
    evs = [e for e in daily_only(all_events) if event_date(e) == today]
    if update and evs:
        evs = with_actuals(evs, local_now)
    cal_ai = []
    for e in evs:
        when = "all day" if e["all_day"] or e.get("holiday") else datetime.fromtimestamp(e["ts"], TZ).strftime("%H:%M")
        act = f", ACTUAL {e['actual']}" if e.get("actual") else ""
        cal_ai.append(f"- {when} {e['country']} {e['title']}{' (holiday)' if e.get('holiday') else ''} "
                      f"(forecast {e.get('forecast') or '-'}, previous {e.get('previous') or '-'}{act})")
    news_start = None
    if update:
        news_start = datetime.fromtimestamp(morning["t"], TZ) if morning else \
            local_now.replace(hour=getattr(C, "MORNING_BIAS_HOUR", 8), minute=0, second=0, microsecond=0)
    news = bias_news(st, items, local_now, start=news_start)
    news_ai = [f"- {datetime.fromtimestamp(it['published'], TZ).strftime('%a %H:%M') if it.get('published') else ''} "
               f"[{it.get('publisher') or ''}] {it['title']}" for it in news]
    news_label = "Headlines since this morning (CET):" if update else "Overnight headlines since US close (CET):"
    data = "\n".join(ai_lines
                     + ["", "Today's scheduled US events (CET):"] + (cal_ai or ["- none"])
                     + ["", news_label] + (news_ai or ["- none"]))
    if update:
        if morning:
            m = (f"US100/US500 {morning['us100']['dir']} {morning['us100']['score']}/10, "
                 f"US30 {morning['us30']['dir']} {morning['us30']['score']}/10. Morning reasons: "
                 + " | ".join(morning.get("reasons") or []))
        else:
            m = "(no morning bias today)"
        mode = BIAS_MODE_UPDATE.format(morning=m)
    else:
        mode = BIAS_MODE_MORNING
    res = ai_json(BIAS_PROMPT.format(now=local_now.strftime("%A %d.%m.%Y %H:%M"), mode=mode, data=data),
                  max_tokens=1200, model=getattr(C, "MORNING_BIAS_MODEL", None))
    date_s = f"{CZ_DAYS[today.weekday()]} {today.day}. {today.month}."
    head = (f"🧭 <b>Bias před otevřením – {date_s} {local_now.strftime('%H:%M')}</b>" if update
            else f"🧭 <b>Ranní bias – {date_s}</b>")
    reasons = []
    if res:
        sides = {"us100": _bias_side(res.get("us100") or {}), "us30": _bias_side(res.get("us30") or {})}
        reasons = [str(r) for r in (res.get("reasons") or [])][:5]
    else:
        # bez AI: jen podle futures (slabší signál, síla max. 5)
        def mech(vals):
            chg = [c for c in vals if c is not None]
            avg = sum(chg) / len(chg) if chg else 0
            return {"dir": "bull" if avg >= 0 else "bear", "score": min(5, int(round(abs(avg) / 0.2)))}
        sides = {"us100": mech([fut_chg.get("NQ=F"), fut_chg.get("ES=F")]), "us30": mech([fut_chg.get("YM=F")])}
    log(f"Bias{' 15:15' if update else ''}: US100/US500 {sides['us100']['dir']} {sides['us100']['score']}/10, "
        f"US30 {sides['us30']['dir']} {sides['us30']['score']}/10 ({'AI' if res else 'bez AI'}, {len(news)} titulků)")
    lines = [head,
             _bias_line("US100/US500", sides["us100"], morning and morning["us100"]),
             _bias_line("US30", sides["us30"], morning and morning["us30"])]
    if reasons:
        lines += ["", f"<b>{'Co se změnilo od rána' if update else 'Proč'}:</b>"] + [f"• {html.escape(r)}" for r in reasons]
    if res and res.get("risk"):
        lines += ["", f"⚠️ <b>Riziko:</b> {html.escape(str(res['risk']))}"]
    lines += [""] + tg_lines
    if evs:
        lines += ["", "📅 <b>Dnes:</b>"] + [fmt_event_line(e) for e in evs]
    if res:
        note = ("<i>Směr = emoji, číslo = síla signálu (0–3 slabý ≈ skoro neutrál, 4–6 střední, 7–8 silný). "
                "Platí od teď do zavírací 22:00, večer porovnám se skutečností.</i>")
    else:
        note = "<i>AI teď není dostupná – bias jen podle futures (síla max. 5/10).</i>"
    lines += ["", note]
    if record:
        rec = {"t": time.time(), "ref": fut_prices, "us100": sides["us100"], "us30": sides["us30"], "reasons": reasons}
        if update:
            if entry is None:
                entry = {"date": today.isoformat()}
                st.setdefault("bias_log", []).append(entry)
            entry["update"] = rec
        else:
            log_ = [b for b in st.get("bias_log", []) if b["date"] != today.isoformat()]
            log_.append(dict(rec, date=today.isoformat()))
            st["bias_log"] = log_[-40:]
    return "\n".join(lines)


GOLD_PROMPT = """You are a gold (XAUUSD) analyst for a day trader whose positions usually last 4-10 hours. \
It is {now} Central European time.
{mode}
Decide the more likely direction of gold for TODAY, measured from now until 22:00 CET, and how strong your \
conviction is. Use ONLY the data below. Main drivers of gold intraday: the US dollar (DXY, EUR/USD, USD/JPY), \
US Treasury yields (rising yields = headwind), Fed rate expectations, US data surprises, safe-haven demand \
(geopolitics, wars, sanctions, risk-off in stocks, VIX), central-bank buying, silver as confirmation, trend / \
momentum and how stretched the price is versus its averages and recent high.

Rules:
- "dir" is always "bull" or "bear", never neutral.
- "score" 0-10 = conviction. 1-3 = weak or mixed signals, 4-6 = moderate, 7-8 = strong and aligned signals, \
9-10 = rare overwhelming situation. Do not exaggerate - most days are 3-6.
- A move that already happened is not by itself a reason for continuation; judge follow-through vs a fade.
- Base every reason on the concrete numbers or headlines given. Do not invent facts.

Return ONLY a JSON object:
{{"xau": {{"dir": "bull", "score": 5}},
 "reasons": ["3-5 short bullet points in Czech, each with a concrete number or headline"],
 "risk": "one short Czech sentence: the main risk that could flip the gold bias today (with CET time if scheduled)"}}

DATA
{data}
"""

GOLD_MODE_MORNING = "This is the MORNING gold bias (sent at 08:00 CET, London open is 09:00).\n"
GOLD_MODE_UPDATE = """This is the UPDATE before the New York open (US stocks open 15:30 CET). This morning's \
gold bias was:
{morning}
Re-evaluate from scratch for the period from now until 22:00 CET. Keep the morning call if the new data support \
it, change the score or direction if they do not. In "reasons" focus on what CHANGED since the morning: \
released US data (actual vs forecast), the dollar and yields since the morning, gold since the morning, \
new headlines.
"""


def gold_market_data(local_now, update=False, morning_ref=None):
    """Data pro bias zlata: (řádky pro AI, řádky pro Telegram, {symbol: cena}, stáří dat v h)."""
    close_ts = last_us_close(local_now).timestamp()
    sym = getattr(C, "GOLD_BIAS_SYMBOL", "GC=F")
    ai, tg = [], []
    d = since_close(sym, close_ts)
    ref = (morning_ref or {}).get(sym)
    since_m = (d["last"] / ref - 1) * 100 if ref else None
    ai.append(f"Gold futures {d['last']:.1f} $: since yesterday's US close (22:00 CET) {_pct(d['chg'], 2)}"
              + (f", since this morning's bias {_pct(since_m, 2)}" if since_m is not None else ""))
    tg.append(f"<b>Zlato:</b> {_num_cz(d['last'], 0)} $ · od uzavírky {_pct(d['chg'])}"
              + (f" · od rána {_pct(since_m)}" if since_m is not None else ""))
    prices, age = {sym: d["last"]}, d["age"]

    rows = []
    for name, s in getattr(C, "GOLD_BIAS_RELATED", []):
        try:
            rows.append((name, since_close(s, close_ts)["chg"]))
        except Exception as e:  # noqa: BLE001
            log(f"Bias zlata {s}: {e}")
    if rows:
        ai.append("Since yesterday's US close: " + ", ".join(f"{n} {_pct(c, 2)}" for n, c in rows))
        tg.append("<b>Od uzavírky:</b> " + " · ".join(f"{n} {_pct(c)}" for n, c in rows))

    rows = []
    for name, s, kind in getattr(C, "MORNING_BIAS_DAILY", []):
        try:
            bars, _ = _yahoo_chart(s, "5d", "1d")
            last, prev = bars[-1][1], bars[-2][1]
            if kind == "yield":
                rows.append((f"{name} {_num_cz(last)} %", f"{(last - prev) * 100:+.0f} bp".replace("-", "−")))
            else:
                rows.append((f"{name} {_num_cz(last, 1)}", _pct((last / prev - 1) * 100)))
        except Exception as e:  # noqa: BLE001
            log(f"Bias zlata {s}: {e}")
    if rows:
        ai.append("Latest quote (change vs previous close): " + ", ".join(f"{a} ({b})" for a, b in rows))
        tg.append("<b>Výnosy / VIX:</b> " + " · ".join(f"{a} ({b})" for a, b in rows))

    try:
        bars, _ = _yahoo_chart(sym, "6mo", "1d")
        cl = [c for _t, c in bars]
        if len(cl) >= 50:
            last = cl[-1]
            ma20, ma50, hi = sum(cl[-20:]) / 20, sum(cl[-50:]) / 50, max(cl)
            ai.append(f"Gold trend (daily closes): {'above' if last > ma20 else 'below'} 20d avg ({ma20:.0f}), "
                      f"{'above' if last > ma50 else 'below'} 50d avg ({ma50:.0f}), last 5 days "
                      f"{_pct((last / cl[-6] - 1) * 100, 2)}, {_pct((last / hi - 1) * 100, 2)} from the 6-month high ({hi:.0f})")
            tg.append(f"<b>Trend:</b> {'nad' if last > ma20 else 'pod'} 20d průměrem, "
                      f"{'nad' if last > ma50 else 'pod'} 50d · 5 dní {_pct((last / cl[-6] - 1) * 100)} · "
                      f"od 6M maxima {_pct((last / hi - 1) * 100)}")
    except Exception as e:  # noqa: BLE001
        log(f"Bias zlata trend: {e}")
    return ai, tg, prices, age


def gold_bias(st, items, all_events, local_now, record=True, update=False):
    """🥇 Bias pro XAUUSD (ráno / před otevřením NY). Zprávy o zlatě se neposílají, jen vstupují do analýzy.
    Vrací text zprávy, nebo None (trh zavřený)."""
    today = local_now.date()
    entry = _today_bias(st, local_now)
    morning = (entry or {}).get("gold") if update else None
    ai_lines, tg_lines, prices, age = gold_market_data(local_now, update, (morning or {}).get("ref"))
    if age is not None and age > 4:
        log(f"Bias zlata: futures se neobchodují ({age:.1f} h) – trh zavřený, neposílám")
        return None
    evs = [e for e in daily_only(all_events) if event_date(e) == today]
    if update and evs:
        evs = with_actuals(evs, local_now)
    cal_ai = []
    for e in evs:
        when = "all day" if e["all_day"] or e.get("holiday") else datetime.fromtimestamp(e["ts"], TZ).strftime("%H:%M")
        act = f", ACTUAL {e['actual']}" if e.get("actual") else ""
        cal_ai.append(f"- {when} {e['country']} {e['title']}{' (holiday)' if e.get('holiday') else ''} "
                      f"(forecast {e.get('forecast') or '-'}, previous {e.get('previous') or '-'}{act})")
    start = None
    if update:
        src = entry if entry and entry.get("us100") else morning  # stejné okno jako indexy → sdílené zprávy
        start = datetime.fromtimestamp(src["t"], TZ) if src else \
            local_now.replace(hour=getattr(C, "MORNING_BIAS_HOUR", 8), minute=0, second=0, microsecond=0)
    gold_news = bias_news(st, items, local_now, start=start, pattern=GOLD_NEWS_RE,
                          limit=getattr(C, "GOLD_BIAS_NEWS_MAX", 20))
    macro = [it for it in bias_news(st, items, local_now, start=start, limit=15)
             if it["title"] not in {g["title"] for g in gold_news}]
    fmt = lambda it: (f"- {datetime.fromtimestamp(it['published'], TZ).strftime('%a %H:%M') if it.get('published') else ''} "
                      f"[{it.get('publisher') or ''}] {it['title']}")
    data = "\n".join(ai_lines
                     + ["", "Today's scheduled US events (CET):"] + (cal_ai or ["- none"])
                     + ["", "Gold-related headlines (CET):"] + ([fmt(i) for i in gold_news] or ["- none"])
                     + ["", "Other important macro / market headlines (CET):"] + ([fmt(i) for i in macro] or ["- none"]))
    if update:
        m = (f"XAUUSD {morning['xau']['dir']} {morning['xau']['score']}/10. Morning reasons: "
             + " | ".join(morning.get("reasons") or [])) if morning else "(no morning gold bias today)"
        mode = GOLD_MODE_UPDATE.format(morning=m)
    else:
        mode = GOLD_MODE_MORNING
    res = ai_json(GOLD_PROMPT.format(now=local_now.strftime("%A %d.%m.%Y %H:%M"), mode=mode, data=data),
                  max_tokens=1000, model=getattr(C, "MORNING_BIAS_MODEL", None))
    if not res or not isinstance(res.get("xau"), dict):
        raise RuntimeError("AI nedostupná – zkusím příště")  # bez AI se bias zlata neposílá
    side = _bias_side(res["xau"])
    reasons = [str(r) for r in (res.get("reasons") or [])][:5]
    log(f"Bias zlata{' 15:15' if update else ''}: {side['dir']} {side['score']}/10 "
        f"({len(gold_news)} zpráv o zlatě, {len(macro)} makro)")
    date_s = f"{CZ_DAYS[today.weekday()]} {today.day}. {today.month}."
    head = (f"🥇 <b>XAUUSD – bias před otevřením NY – {date_s} {local_now.strftime('%H:%M')}</b>" if update
            else f"🥇 <b>XAUUSD – ranní bias – {date_s}</b>")
    lines = [head, _bias_line("XAUUSD", side, morning and morning["xau"])]
    if reasons:
        lines += ["", f"<b>{'Co se změnilo od rána' if update else 'Proč'}:</b>"] + [f"• {html.escape(r)}" for r in reasons]
    if res.get("risk"):
        lines += ["", f"⚠️ <b>Riziko:</b> {html.escape(str(res['risk']))}"]
    lines += [""] + tg_lines
    lines += ["", "<i>Směr = emoji, číslo = síla signálu (0–3 slabý ≈ skoro neutrál, 4–6 střední, 7–8 silný). "
                  "Platí od teď do 22:00, večer porovnám se skutečností.</i>"]
    if record:
        rec = {"t": time.time(), "ref": prices, "xau": side, "reasons": reasons}
        if entry is None:
            entry = {"date": today.isoformat()}
            st.setdefault("bias_log", []).append(entry)
        entry["gold_update" if update else "gold"] = rec
    return "\n".join(lines)


def _bias_hit(side, chg):
    return (chg > 0) == (side["dir"] == "bull")


def _bias_result(rec, close):
    """Pohyb futures od času biasu do uzavírky 22:00: {"us100": %, "us30": %}."""
    chg = {}
    for sym, ref in (rec.get("ref") or {}).items():
        try:
            bars, _ = _yahoo_chart(sym, "2d", "15m")
            at_close = [c for t, c in bars if t < close.timestamp()]
            if at_close and ref:
                chg[sym] = (at_close[-1] / ref - 1) * 100
        except Exception as e:  # noqa: BLE001
            log(f"Vyhodnocení biasu {sym}: {e}")
    res = {}
    big = [chg[s] for s in ("NQ=F", "ES=F") if s in chg]
    if big:
        res["us100"] = sum(big) / len(big)
    if "YM=F" in chg:
        res["us30"] = chg["YM=F"]
    gold = getattr(C, "GOLD_BIAS_SYMBOL", "GC=F")
    if gold in chg:
        res["xau"] = chg[gold]
    return res


BIAS_KEYS = (("us100", "US100/US500"), ("us30", "US30"), ("xau", "XAUUSD"))


def _bias_recs(entry):
    """[(záznam, "ráno" | "15:15")] – indexy i zlato z jednoho dne."""
    out = [(entry, "ráno")] if entry.get("us100") else []
    out += [(entry[k], t) for k, t in (("update", "15:15"), ("gold", "ráno"), ("gold_update", "15:15")) if entry.get(k)]
    return out


def bias_eval_lines(st, local_now):
    """Večer: dnešní bias (ranní i z 15:15) vs. skutečný pohyb futures do uzavírky 22:00."""
    entry = _today_bias(st, local_now)
    close = last_us_close(local_now)
    if not entry or close.astimezone(TZ).date() != local_now.date():
        return []
    out = []
    for rec, title in _bias_recs(entry):
        if not rec.get("ref"):
            continue
        res = _bias_result(rec, close)
        if not res:
            continue
        rec["res"] = res
        for key, label in BIAS_KEYS:
            if key in res and key in rec:
                side = rec[key]
                icon, word = _side_word(side)
                ok = "✅" if _bias_hit(side, res[key]) else "❌"
                out.append(f"{icon} {title}: {label} {word} {side['score']}/10 ({bias_strength(side['score'])}) "
                           f"→ {_pct(res[key])} {ok}")
    if not out:
        return []
    return ["", "🧭 <b>Bias vs. skutečnost</b> <i>(od zprávy do zavírací 22:00)</i>"] + out


def bias_week_line(st, monday):
    """Úspěšnost biasu za týden (do sobotních Novinek týdne)."""
    week = [b for b in st.get("bias_log", []) if b["date"] >= monday.date().isoformat()]
    parts = []
    for key, label in BIAS_KEYS:
        for title in ("ráno", "15:15"):
            rows = [r for b in week for r, t in _bias_recs(b) if t == title and key in (r.get("res") or {}) and key in r]
            if rows:
                hits = sum(_bias_hit(r[key], r["res"][key]) for r in rows)
                parts.append(f"{title} {label} {hits}/{len(rows)}")
    if not parts:
        return []
    return ["", "🧭 <b>Bias tento týden sedl:</b> " + " · ".join(parts)]


def glossary_text(local_now, cached_events=None):
    """Nedělní slovníček: zkratky z nadcházejícího týdne (s časem a dopadem) + zbytek slovníku."""
    entries = [(abbr, re.compile(p, FLAGS_I) if p else None, what, how)
               for abbr, p, what, how in getattr(C, "GLOSSARY", [])]
    # ForexFactory začíná týden nedělí → v neděli feed „thisweek“ obsahuje nadcházející týden
    week, err = {}, None
    try:
        raw = json.loads(fetch(C.CALENDAR_URL))
    except Exception as e:  # noqa: BLE001
        log(f"Slovníček: kalendář nedostupný ({e}), beru uložené události")
        # záloha: události uložené z hodinového stahování (jen vysoký dopad)
        raw = [{"title": ev["title"], "country": ev["country"], "impact": ev.get("impact", "High"),
                "date": datetime.fromtimestamp(ev["ts"], UTC).isoformat()}
               for ev in (cached_events or []) if not ev.get("holiday")]
        err = None if raw else e
    now_ts = local_now.timestamp()
    for e in raw:
        if e.get("country") not in C.DAILY_CURRENCIES or e.get("impact") not in getattr(
                C, "GLOSSARY_IMPACTS", ["High"]):
            continue
        dt = datetime.fromisoformat(e["date"]).astimezone(TZ)
        if dt.timestamp() < now_ts:
            continue
        abbr = next((a for a, r, _w, _h in entries if r and r.search(e.get("title", ""))), None)
        if abbr:
            week.setdefault(abbr, []).append(dt)
    lines = ["📖 <b>Zkratky na tento týden</b>"]
    if week:
        days = sorted(d for ds in week.values() for d in ds)
        span = f"{days[0].day}. {days[0].month}."
        if days[-1].date() != days[0].date():
            span += f"–{days[-1].day}. {days[-1].month}."
        lines[0] = f"📖 <b>Zkratky na týden {span}</b>"
        lines += ["", "📅 <b>Tento týden vychází</b> <i>(USD)</i>"]
        for abbr, _r, what, how in sorted((x for x in entries if x[0] in week), key=lambda x: min(week[x[0]])):
            when = ", ".join(sorted({f"{CZ_DAYS[d.weekday()][:2]} {d.day}. {d.month}. "
                                     + ("" if (d.hour, d.minute) == (0, 0) else d.strftime("%H:%M"))
                                     for d in week[abbr]}))
            lines += ["", f"<b>{html.escape(abbr)}</b> – <i>{when.strip()}</i>",
                      html.escape(what[0].upper() + what[1:])]
            if how:
                lines.append(f"↕️ {html.escape(how)}")
    elif err:
        lines.append("<i>Kalendář na týden se nepodařilo stáhnout – posílám celý slovník.</i>")
    rest = [(a, w) for a, _r, w, _h in entries if a not in week]
    if rest:
        lines += ["", "📚 <b>Další zkratky</b>" if week else "📚 <b>Zkratky</b>"]
        lines += [f"• <b>{html.escape(a)}</b> – {html.escape(w)}" for a, w in rest]
    terms = getattr(C, "GLOSSARY_TERMS", [])
    if terms:
        lines += ["", "🔤 <b>Jak číst kalendář</b>"]
        lines += [f"• <b>{html.escape(a)}</b> – {html.escape(w)}" for a, w in terms]
    return "\n".join(lines)


def replay(tg, start, end):
    """Zpětně pošle zprávy z okna start–end (místní čas) podle AKTUÁLNÍCH pravidel:
    pravidla → AI hodnocení → jen DAILY_GROUPS s hodnocením ≥ ALERT_AI_MIN, cooldown firem, denní limit.
    Na konec přidá ropu (max. WEEKLY_OIL_MAX nejdůležitějších). Bere z Google News."""
    items = gnews_window(start, end)
    cands, toks = [], []
    for it in sorted(items, key=lambda x: x.get("published") or 0):
        score, _r = score_item(it, [])
        if score < C.SCORE_THRESHOLD:
            continue
        tk = tokens(it["title"])
        if any(similarity(tk, t) >= C.DUPLICATE_SIMILARITY for t in toks):
            continue
        toks.append(tk)
        cands.append((score, it))
    # u dlouhých oken jen nejsilnější kandidáti (podle pravidel), pak zpět chronologicky
    cands = sorted(sorted(cands, key=lambda x: -x[0])[:175], key=lambda x: x[1]["published"])
    when = f"{start.day}. {start.month}. {start:%H:%M} – {end.day}. {end.month}. {end:%H:%M}"
    picked, oil, last_topic, per_day = [], [], {}, {}
    groups = getattr(C, "DAILY_GROUPS", AI_GROUPS)
    by_day = {}
    for score, it in cands:
        by_day.setdefault(datetime.fromtimestamp(it["published"], TZ).date(), []).append((score, it))
    rated_all = []
    for day_, lst in sorted(by_day.items()):
        cutoff = datetime.combine(day_, datetime.min.time(), TZ).timestamp() - 12 * 3600
        recent = [it["title"] for _s, it in picked if it["published"] >= cutoff]
        rated = ai_rate([it for _s, it in lst], recent=recent)
        if rated is None:
            tg.send(f"🔁 Zpětná ukázka {when}: AI hodnocení je nedostupné, nic neposílám.")
            return
        rated_all = list(zip(lst, rated))
        picked += _replay_pick(rated_all, groups, oil, last_topic, per_day)
    picked.sort(key=lambda x: x[1]["published"])
    tg.send(f"🔁 <b>Zpětně: zprávy {when}</b>\n<i>Podle nových pravidel: jen USD, US100/US500, US30 a tech akcie, "
            f"hodnocení ≥ {getattr(C, 'ALERT_AI_MIN', 7)}/10 – {len(picked)} zpráv. Zdroj: Google News "
            "(rychlé squawky FinancialJuice zpětně dostupné nejsou).</i>")
    for score, it in picked:
        tg.send(format_alert(it, score), silent=True)
    lines = oil_week_lines(oil)
    if lines:
        tg.send("\n".join(lines).strip(), silent=True)


def _replay_pick(rated_pairs, groups, oil, last_topic, per_day):
    picked = []
    for (score, it), ai in rated_pairs:
        if not ai:
            continue
        it["ai"] = ai
        if ai["group"] == "oil" and not ai.get("repeat") and ai["impact"] >= getattr(C, "WEEKLY_OIL_MIN", 5):
            oil.append(dict(ai, t=it["published"], title=it["title"], pub=it.get("publisher") or "",
                            link=it.get("link", "")))
        day = datetime.fromtimestamp(it["published"], TZ).date()
        over_cap = per_day.get(day, 0) >= getattr(C, "DAILY_SOFT_CAP", 99)
        need = getattr(C, "ALERT_AI_MIN_AFTER_CAP" if over_cap else "ALERT_AI_MIN", 7)
        if ai["group"] not in groups or ai["impact"] < need or ai.get("repeat"):
            continue
        topic = next((tc for tc in TOPICS_RE if tc[1].search(it["title"])), None)
        if topic:
            if it["published"] - last_topic.get(topic[0], -1e12) < topic[2] * 3600:
                continue
            last_topic[topic[0]] = it["published"]
        per_day[day] = per_day.get(day, 0) + 1
        picked.append((score, it))
        log(f"REPLAY [{ai['impact']}/10 {ai['group']}] {it['title']}")
    return picked


def bias_task(st, items, events, local_now, tg, silent):
    """🧭 Ranní bias po–pá v MORNING_BIAS_HOUR (při výpadku zkouší do MORNING_BIAS_UNTIL)."""
    today = local_now.date().isoformat()
    if (not getattr(C, "MORNING_BIAS", False) or st.get("bias_date") == today
            or local_now.weekday() not in getattr(C, "MORNING_BIAS_DAYS", [0, 1, 2, 3, 4])
            or local_now.hour < getattr(C, "MORNING_BIAS_HOUR", 8)):
        return
    if local_now.hour >= getattr(C, "MORNING_BIAS_UNTIL", 11):
        st["bias_date"] = today  # pozdě – dnešní bias už nemá smysl
        return
    try:
        msg = morning_bias(st, items, events, local_now)
        if msg is None or tg.send(msg, silent=silent):
            st["bias_date"] = today
    except Exception as e:  # noqa: BLE001
        log(f"Ranní bias selhal (zkusím příště): {e}")


def gold_bias_task(st, items, events, local_now, tg, silent, update=False):
    """🥇 Bias pro XAUUSD – ráno (spolu s indexy) a před otevřením NY (15:15)."""
    if not getattr(C, "GOLD_BIAS", False):
        return
    today = local_now.date().isoformat()
    key = "gold_update_date" if update else "gold_bias_date"
    hm = (local_now.hour, local_now.minute)
    start = tuple(getattr(C, "BIAS_UPDATE_TIME", (15, 15))) if update else (getattr(C, "MORNING_BIAS_HOUR", 8), 0)
    until = tuple(getattr(C, "BIAS_UPDATE_UNTIL", (15, 50))) if update else (getattr(C, "MORNING_BIAS_UNTIL", 11), 0)
    if (st.get(key) == today or local_now.weekday() not in getattr(C, "MORNING_BIAS_DAYS", [0, 1, 2, 3, 4])
            or hm < start):
        return
    if hm >= until:
        st[key] = today
        return
    try:
        msg = gold_bias(st, items, events, local_now, update=update)
        if msg is None or tg.send(msg, silent=silent):
            st[key] = today
    except Exception as e:  # noqa: BLE001
        log(f"Bias zlata selhal (zkusím příště): {e}")


def bias_update_task(st, items, events, local_now, tg, silent):
    """🧭 Aktualizace biasu před otevřením US trhu (po–pá, BIAS_UPDATE_TIME)."""
    today = local_now.date().isoformat()
    hm = (local_now.hour, local_now.minute)
    if (not getattr(C, "BIAS_UPDATE", False) or st.get("bias_update_date") == today
            or local_now.weekday() not in getattr(C, "MORNING_BIAS_DAYS", [0, 1, 2, 3, 4])
            or hm < tuple(getattr(C, "BIAS_UPDATE_TIME", (15, 15)))):
        return
    if hm >= tuple(getattr(C, "BIAS_UPDATE_UNTIL", (15, 50))):
        st["bias_update_date"] = today  # pozdě – US trh už běží
        return
    try:
        msg = morning_bias(st, items, events, local_now, update=True)
        if msg is None or tg.send(msg, silent=silent):
            st["bias_update_date"] = today
    except Exception as e:  # noqa: BLE001
        log(f"Bias před otevřením selhal (zkusím příště): {e}")


def run(args):
    st = load_state(args.state)
    tg = Telegram(dry_run=args.dry_run)
    local_now = datetime.now(TZ)
    silent = is_quiet(local_now)
    health_alerts = []

    if getattr(args, "setup_bot", False):
        setup_bot_profile(tg)
        return

    if getattr(args, "replay_from", None):
        start = datetime.strptime(args.replay_from.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        end = datetime.strptime(args.replay_to.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        replay(tg, start, end)
        return

    events, _ = refresh_calendar(st, force=args.test)
    items = collect_items(st, health_alerts)

    if getattr(args, "weekly", False):
        tg.send(weekly_report(st, events, local_now, getattr(args, "weeks_back", 0)))
        if not args.test:
            save_state(st, args.state)
            return

    if getattr(args, "value", False) or getattr(args, "evening", False) or getattr(args, "bias", False) \
            or getattr(args, "bias_update", False) or getattr(args, "gold_bias", False) \
            or getattr(args, "digest", False) or getattr(args, "glossary", False):
        if args.value:
            tg.send(morning_value_text(local_now) or "💰 Data za včerejšek zatím nejsou k dispozici.")
        if args.glossary:
            tg.send(glossary_text(local_now, events))
        if args.digest:
            tg.send(day_digest(st, local_now) or "🗞 Souhrn zpráv: dnes nic k odeslání.")
        if args.bias:
            tg.send(morning_bias(st, items, events, local_now)
                    or "🧭 Ranní bias: US trh je dnes zavřený (futures se neobchodují).")
            if getattr(C, "GOLD_BIAS", False):
                msg = gold_bias(st, items, events, local_now)
                if msg:
                    tg.send(msg)
        if args.gold_bias:  # jen ukázka – nezapisuje se do vyhodnocení
            tg.send(gold_bias(st, items, events, local_now, record=False)
                    or "🥇 XAUUSD bias: trh se zlatem je teď zavřený.")
        if args.bias_update:
            tg.send(morning_bias(st, items, events, local_now, update=True)
                    or "🧭 Bias před otevřením: US trh je dnes zavřený (futures se neobchodují).")
            if getattr(C, "GOLD_BIAS", False):
                msg = gold_bias(st, items, events, local_now, update=True)
                if msg:
                    tg.send(msg)
        if args.evening:
            msg = evening_summary(daily_only(events), local_now, with_markets=True)
            tg.send(msg or "📅 Večerní přehled: nic k odeslání.")
            if getattr(C, "MARKET_VALUE_EVENING", False):
                tg.send(evening_value_text(local_now) or "💰 Data za dnešek zatím nejsou k dispozici.")
        if not args.test:
            save_state(st, args.state)
            return

    if args.test:
        run_test(st, tg, items, events, local_now)
        save_state(st, args.state)
        return

    handle_commands(st, tg, events, items, local_now)

    # První spuštění: jen si zapamatuj aktuální zprávy, ať nepřijde lavina starých
    if not st["initialized"]:
        for it in items:
            st["seen"][it["id"]] = time.time()
        if C.DAILY_SUMMARY_HOUR is not None and local_now.hour >= C.DAILY_SUMMARY_HOUR:
            st["summary_date"] = local_now.date().isoformat()
        eh = getattr(C, "EVENING_SUMMARY_HOUR", None)
        if eh is not None and local_now.hour >= eh:
            st["evening_date"] = local_now.date().isoformat()
        st["initialized"] = True
        tg.send(
            "✅ <b>Red News bot běží.</b>\nOd teď ti budu posílat jen zprávy s velkým dopadem "
            "na USD, indexy a komodity + červené události z kalendáře."
        )
        save_state(st, args.state)
        return

    active = calendar_tasks(st, events, local_now, tg, silent)
    bias_task(st, items, events, local_now, tg, silent)
    gold_bias_task(st, items, events, local_now, tg, silent)
    bias_update_task(st, items, events, local_now, tg, silent)
    gold_bias_task(st, items, events, local_now, tg, silent, update=True)
    picked = select_alerts(st, items, active)

    if picked:
        if len(picked) <= C.MAX_SEPARATE_MESSAGES_PER_RUN:
            for score, it in picked:
                tg.send(format_alert(it, score), silent=silent)
        else:
            tg.send(format_digest(picked), silent=silent)
        t = time.time()
        for score, it in picked:
            st["sent"].append({"t": t, "tok": sorted(tokens(it["title"])), "title": it["title"]})
            st["week_log"].append({
                "t": t, "title": it["title"], "cz": display_title(it)[0], "pub": it["publisher"],
                "score": score, "tags": asset_tags(it["title"]), "link": it.get("link", ""),
                "ai": it.get("ai"),
            })

    for msg in health_alerts:
        tg.send(msg, silent=True)

    due, wkey = weekly_due(st, local_now)
    if due and tg.send(weekly_report(st, events, local_now), silent=silent):
        st["weekly_key"] = wkey
        if getattr(C, "WEEK_DIGEST", False):
            try:
                msg = week_digest_text(st, local_now)
                if msg:
                    tg.send(msg, silent=silent)
            except Exception as e:  # noqa: BLE001
                log(f"Novinky týdne selhaly: {e}")

    save_state(st, args.state)
    log(f"Hotovo: {len(items)} položek, posláno {len(picked)}.")


def run_test(st, tg, items, events, local_now):
    h = st["health"].setdefault("ForexFactory web", {"fails": 0, "alerted": False, "error": "", "count": 0})
    try:
        evs = ff_week_events(local_now.date() - timedelta(days=local_now.weekday() + 7))
        h.update(fails=0, error="", count=len(evs))
    except Exception as e:  # noqa: BLE001
        h.update(fails=1, error=f"{type(e).__name__}: {e}"[:200], count=0)
    tg.send("🧪 <b>Test Red News bota</b>\n\n" + health_text(st) + "\n\n" + top_text(items))
    tg.send(daily_summary(daily_only(events), local_now))
    ev = evening_summary(daily_only(events), local_now)
    if ev:
        tg.send(ev)
    tg.send(help_text())


def main():
    ap = argparse.ArgumentParser(description="Red News Telegram bot")
    ap.add_argument("--test", action="store_true", help="pošle testovací zprávu a stav zdrojů")
    ap.add_argument("--dry-run", action="store_true", help="nic neposílá, jen vypíše")
    ap.add_argument("--weekly", action="store_true", help="pošle týdenní souhrn hned")
    ap.add_argument("--weeks-back", type=int, default=0, help="souhrn za N týdnů zpět (1 = minulý týden)")
    ap.add_argument("--value", action="store_true", help="pošle ranní 💰 za včerejšek hned")
    ap.add_argument("--evening", action="store_true", help="pošle večerní přehled (trhy + zítřek) hned")
    ap.add_argument("--bias", action="store_true", help="pošle ranní 🧭 bias pro indexy hned")
    ap.add_argument("--setup-bot", action="store_true", help="nastaví botovi jméno a profilovou fotku")
    ap.add_argument("--gold-bias", action="store_true", help="pošle ukázku 🥇 biasu pro XAUUSD hned (bez zápisu)")
    ap.add_argument("--bias-update", action="store_true", help="pošle 🧭 bias před otevřením (15:15) hned")
    ap.add_argument("--digest", action="store_true", help="pošle souhrn zpráv dne po kategoriích hned")
    ap.add_argument("--glossary", action="store_true", help="pošle nedělní slovníček zkratek hned")
    ap.add_argument("--replay-from", help="zpětná ukázka zpráv od (místní čas, 'YYYY-MM-DD HH:MM')")
    ap.add_argument("--replay-to", help="… do (místní čas, 'YYYY-MM-DD HH:MM')")
    ap.add_argument("--state", default="state.json", help="soubor se stavem")
    run(ap.parse_args())


if __name__ == "__main__":
    main()
