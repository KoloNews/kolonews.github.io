#!/usr/bin/env python3
"""Збирач новин для сайту «Коло Новин».

Що робить:
1. Завантажує всі RSS-стрічки з feeds.py (видання 4 мовами) в одну спільну стрічку.
2. Залишає тільки новини за останні 24 години.
3. Об'єднує однакові події з різних джерел і мов в одну «історію».
4. Розкладає історії по категоріях: світ, Європа і Азія, США, Китай, Україна, Росія.
5. Для кожної мови сайту бере оригінал (якщо видання пише цією мовою) або машинний
   переклад Google; якщо переклад не вдався — залишає оригінал.
6. Записує результат у data/<мова>.json — однаковий набір історій для всіх мов.

Запуск: python3 collector/fetch_news.py
Потрібен лише Python 3, сторонні бібліотеки не потрібні.
"""

from __future__ import annotations

import concurrent.futures as cf
import hashlib
import html
import json
import math
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from feeds import FEEDS  # noqa: E402
from keywords import COUNTRIES, EURASIA, STOPWORDS, TOPICS  # noqa: E402
import ai_writer  # noqa: E402
import images  # noqa: E402
from translator import Translator  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
META_CACHE_FILE = DATA / "meta_cache.json"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15"
WINDOW = timedelta(hours=48)       # збираємо новини за 48 год, але на сайті лишаються:
SHOW_WINDOW = timedelta(hours=24)  # звичайні — 24 год,
BIG_SOURCES = 8                    # великі (≥ стількох видань, як смерть Баффета) — усі 48 год (рішення користувача)
PER_SECTION = 15           # не більше стількох історій у кожному поєднанні «розділ × регіон»
META_LOOKUPS = 900         # скільки нових сторінок статей максимум відкрити за запуск (опис і фото)
MAX_IMAGES = 8             # скільки фото в галереї історії
TEXT_LIMIT = 700           # скільки символів опису брати від кожного джерела

TOPIC_RE = {t: re.compile(p, re.I) for t, p in TOPICS.items()}
# Порядок розділів на сайті. «Популярне» — усі новини за рейтингом.
TOPIC_IDS = ["popular", "tech", "economy", "crime", "sport", "science", "games", "crypto"]
# У цих розділах лише «Весь світ» (рішення користувача); в інших — усі регіони
WORLD_ONLY = {"science", "games", "crypto"}
REGION_IDS = ["world", "eurasia", "us", "cn", "ua"]  # Росію прибрано з регіонів (рішення користувача)
AI_CACHE_FILE = DATA / "ai_cache.json"
IMG_CACHE_FILE = DATA / "img_cache.json"
COUNTRY_RE = {lang: {c: re.compile(p, re.I) for c, p in d.items()} for lang, d in COUNTRIES.items()}
EURASIA_RE = {lang: re.compile(p, re.I) for lang, p in EURASIA.items()}


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- завантаження

def http_get(url: str, timeout: int = 20, limit: int | None = None) -> bytes:
    url = urllib.parse.quote(url, safe=":/?&=%#+,;@~")  # кирилиця/ієрогліфи в адресі
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit) if limit else r.read()


def local(tag: str) -> str:
    """'{namespace}title' -> 'title'"""
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


# хвости RSS на кшталт «Читати далі» / «Read more» — у тексті новини вони зайві
READ_MORE_RE = re.compile(
    r"\s*(?:\[\s*(?:…|\.\.\.)\s*\]|\[\s*read more\s*\])\s*$"
    r"|\s*(?:read more|continue reading|read the full (?:story|article)|keep reading|more\.\.\.|"
    r"читати далі|читати повністю|детальніше|подробнее|читать далее|читать полностью|阅读全文|阅读更多)"
    r"\s*(?:\.\.\.|…|»|›|→|>)?\s*$", re.I)


def clean(text: str | None) -> str:
    if not text:
        return ""
    text = html.unescape(text)
    text = TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = READ_MORE_RE.sub("", text)
    return WS_RE.sub(" ", text).strip()


def shorten(text: str, limit: int = 300) -> str:
    text = READ_MORE_RE.sub("", text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # обрізаємо по кінцю речення, якщо можна
    for mark in (". ", "。", "! ", "? ", "！", "？"):
        i = cut.rfind(mark)
        if i > limit * 0.5:
            return cut[: i + 1].strip()
    i = cut.rfind(" ")
    return (cut[:i] if i > limit * 0.6 else cut).rstrip(",;:—- ") + "…"


def parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        d = None
    if d is None:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


IMG_IN_HTML = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"']", re.I)


# збірні огляди «головне за день» — про багато подій одразу; вони склеюють різні новини в одну (як VOA今日焦点:
# Баффет + Хуанг), тому їх не беремо
DIGEST_RE = re.compile(r"今日焦点|早报|晚报|要闻速览|新闻速览|一周回顾|morning briefing|evening briefing|briefing:|"
                       r"the download|newsletter|week in review|news roundup|key events|головне за (день|тиждень|ніч)|"
                       r"дайджест|що відомо на ранок|главное за (день|неделю|ночь)|итоги (дня|недели)|вечерний выпуск", re.I)
PLACEHOLDER_IMG = re.compile(r"/default\.(jpe?g|png|webp)|placeholder|no[-_]?image|/logo", re.I)


def better_image(url: str) -> str:
    if PLACEHOLDER_IMG.search(url):  # заглушки з логотипом видання — не фото
        return ""
    # BBC віддає в RSS маленькі картинки 240px — беремо 800px
    url = re.sub(r"(ichef\.bbci\.co\.uk/[^ ]*?/)(\d{2,3})(/)", lambda m: m.group(1) + "800" + m.group(3), url, count=1)
    # Phys.org / ScienceX віддають у RSS мініатюру 90×90 (/tmb/) — та сама картинка є 800px (/800a/)
    url = re.sub(r"(b-cdn\.net/csz/news/)tmb/", r"\g<1>800a/", url)
    return url.replace("&amp;", "&")


def parse_feed(raw: bytes, source: str, hints: list[str]) -> list[dict]:
    root = ET.fromstring(raw)
    items = []
    for node in root.iter():
        if local(node.tag) not in ("item", "entry"):
            continue
        it = {"source": source, "hints": hints}
        title = link = desc = content = date = ""
        images: list[tuple[int, str]] = []  # (ширина, адреса)
        for ch in node.iter():
            if ch is node:
                continue
            name = local(ch.tag)
            text = (ch.text or "").strip()
            if name == "title" and not title:
                title = text
            elif name == "link" and not link:
                link = text or ch.get("href", "")
            elif name in ("description", "summary") and not desc:
                desc = text
            elif name == "encoded" and not content:
                content = text
            elif name in ("pubdate", "date", "published", "updated") and not date:
                date = text
            elif name in ("thumbnail", "content", "enclosure"):
                url = ch.get("url") or ""
                typ = (ch.get("type") or "") + (ch.get("medium") or "")
                if url and (name == "thumbnail" or "image" in typ or (not typ and re.search(r"\.(jpe?g|png|webp)", url, re.I))):
                    try:
                        w = int(ch.get("width") or 0)
                    except ValueError:
                        w = 0
                    images.append((w, url))
        if not title or not link:
            continue
        if not images:
            m = IMG_IN_HTML.search(content or desc or "")
            if m:
                images.append((0, m.group(1)))
        published = parse_date(date)
        if not published:
            continue
        summary = clean(desc) or clean(content)
        t = clean(title)
        if summary.startswith(t):
            summary = summary[len(t):].lstrip(" .:—-")
        it.update(
            title=t,
            url=link.strip(),
            summary=shorten(summary),
            full=shorten(summary, TEXT_LIMIT),
            time=published,
            image=better_image(max(images)[1]) if images else "",
        )
        items.append(it)
    return items


def fetch_one(lang: str, feed: tuple) -> tuple[str, list[dict], str | None]:
    source, url, hints = feed
    err = None
    for attempt in range(3):  # повторюємо, якщо мережа «моргнула»
        try:
            items = [i for i in parse_feed(http_get(url, timeout=25), source, hints) if not DIGEST_RE.search(i["title"])]
            return lang, items, None
        except Exception as e:  # стрічка може тимчасово не працювати — не страшно
            err = e
            time.sleep(2 * (attempt + 1))
    return lang, [], f"{source} ({url}): {err}"


# ---------------------------------------------------------------- групування

WORD_RE = re.compile(r"[\w'’]+", re.U)
HAN_RE = re.compile(r"[一-鿿]+")


def fold(text: str) -> str:
    """Kraków → krakow: прибираємо наголоси й діакритику."""
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def tokens(text: str, lang: str) -> set[str]:
    text = fold(text.lower()) if lang == "en" else text.lower()
    out: set[str] = set()
    if lang == "zh":
        for run in HAN_RE.findall(text):
            out.update(run[i : i + 2] for i in range(len(run) - 1))
        text = HAN_RE.sub(" ", text)
    stop = STOPWORDS.get(lang, set())
    for w in WORD_RE.findall(text):
        if w.isdigit():
            if len(w) >= 2:
                out.add(w)
            continue
        if len(w) < 4 or w in stop:
            continue
        out.add(w[:6] if lang in ("uk", "ru", "en") else w)
    return out


def same_story(a: set[str], b: set[str], lang: str, idf: dict[str, float]) -> bool:
    """Дві новини про одне, якщо в заголовках багато спільних слів.
    Рідкісні слова (назви, імена) важать більше, ніж часті («атака», «світло»)."""
    if not a or not b:
        return False
    shared = a & b
    if len(shared) < (4 if lang == "zh" else 3):
        return False
    w = lambda s: sum(idf.get(t, 1.0) for t in s)  # noqa: E731
    return w(shared) / min(w(a), w(b)) >= 0.55


def cluster(items: list[dict]) -> list[list[dict]]:
    """Групуємо за англійськими заголовками (оригінал або переклад),
    тому одна подія з видань різними мовами стає однією історією."""
    items = sorted(items, key=lambda x: x["time"], reverse=True)
    for it in items:
        it["_tk"] = tokens(it["en_title"], "en")
    df: dict[str, int] = {}
    for it in items:
        for t in it["_tk"]:
            df[t] = df.get(t, 0) + 1
    n = max(len(items), 1)
    idf = {t: math.log((n + 1) / (c + 0.5)) for t, c in df.items()}
    groups: list[list[dict]] = []
    for it in items:
        for g in groups:
            if any(same_story(it["_tk"], other["_tk"], "en", idf) for other in g[:6]):
                g.append(it)
                break
        else:
            groups.append([it])
    return groups


# ---------------------------------------------------------------- категорії

def categorize(group: list[dict]) -> list[str]:
    """Перевіряємо і англійський заголовок, і оригінальний текст його мовою."""
    title_hit: set[str] = set()
    text_count: dict[str, int] = {}
    eur_title, eur_count = False, 0
    for i in group:
        checks = [("en", i["en_title"], i["en_title"])]
        if i["lang"] in COUNTRY_RE:  # для традиційних ієрогліфів — лише переклад
            checks.append((i["lang"], i["title"], f"{i['title']} {i['summary']}"))
        for lang, title, text in checks:
            for c, rx in COUNTRY_RE[lang].items():
                if rx.search(title):
                    title_hit.add(c)
                text_count[c] = text_count.get(c, 0) + len(rx.findall(text))
            if EURASIA_RE[lang].search(title):
                eur_title = True
            eur_count += len(EURASIA_RE[lang].findall(text))
    # країна має бути в заголовку або згадана в тексті щонайменше двічі
    found = [c for c in ("us", "cn", "ua", "ru") if c in title_hit or text_count.get(c, 0) >= 2]
    hints = {h for i in group for h in i["hints"]}
    for c in ("us", "cn"):  # стрічка про конкретну країну (підказка у feeds.py)
        if c in hints and c not in found:
            found.append(c)
    cats = ["world"]
    if eur_title or eur_count >= 2 or ("eurasia" in hints and not found):
        cats.append("eurasia")
    return cats + found


PALETTE = ["#2f5d8a", "#7a3b5c", "#2e6b5a", "#8a5a2b", "#4b3f8a", "#7a2f2f", "#3f6b2e", "#2b6c7a", "#6b5a2e", "#5c3f7a"]
SITE_LANGS = ("uk", "en", "zh", "ru")
MAX_SOURCES = 15


TEXT_CARD_RE = re.compile(r"/automatic-og/|/imgly/share/|/share[-_]?image|og[-_]?image|/social[-_]?card|/og/|/opengraph|/static/previews/", re.I)


def central(items: list[dict]) -> dict:
    """Найтиповіша публікація історії: її англійський заголовок має найбільше спільних слів з іншими.
    Так заголовок історії без тексту ШІ відповідає головній події, а не окремій статті."""
    if len(items) < 3:
        return min(items, key=lead_key)
    tks = [tokens(i["en_title"], "en") for i in items]
    def score(k):
        return sum(len(tks[k] & tks[m]) for m in range(len(items)) if m != k)
    # при рівному збігу — коротший (загальніший) заголовок, далі — вище у списку джерел
    best = max(range(len(items)), key=lambda k: (score(k), -len(tks[k]), -items[k]["prio"]))
    return items[best]


def lead_key(i: dict):
    # з описом і фото — краще; далі — вище у списку feeds.py; далі — новіше
    return (not i["summary"], not i["image"], i["prio"], -i["time"].timestamp())


def topics_of(group: list[dict]) -> list[str]:
    """Теми: тематична стрічка (підказка t:...) або ключові слова в англійському заголовку."""
    found = {h[2:] for i in group for h in i["hints"] if h.startswith("t:")}
    text = " ".join(i["en_title"] for i in group)
    text += " " + " ".join(i["summary"] for i in group if i["lang"] == "en")
    for t, rx in TOPIC_RE.items():
        if len(rx.findall(text)) >= (1 if t in ("sport", "games", "science") else 2) or rx.search(" ".join(i["en_title"] for i in group[:1])):
            found.add(t)
    return [t for t in TOPICS if t in found]


def build_base(group: list[dict], now: datetime) -> dict:
    lead = central(group)
    image = lead["image"] or next((i["image"] for i in group if i["image"]), "")
    latest = max(i["time"] for i in group)
    seen, items = set(), []
    for i in sorted(group, key=lambda i: i["time"], reverse=True):
        if i["url"] not in seen:
            seen.add(i["url"])
            items.append(i)
    n_src = len({i["source"] for i in items})
    n_lang = len({i["lang"].split("-")[0] for i in items})
    hours = (now - latest).total_seconds() / 3600
    # стабільний id: за найпершою публікацією — не змінюється, коли додаються нові джерела
    first = min(group, key=lambda i: (i["time"], i["url"]))
    sid = hashlib.md5(first["url"].encode()).hexdigest()[:10]
    return {
        "id": sid,
        "image": image,
        "time": latest.isoformat(),
        "first": first["time"].isoformat(),
        "cats": categorize(group),
        "topics": topics_of(group),
        "sourceCount": n_src,
        "long": n_src >= BIG_SOURCES,  # велика подія — на сайті 48 год
        "color": PALETTE[int(sid, 16) % len(PALETTE)],
        "score": round(n_src * 3 + n_lang * 2 + len(items) * 0.5 + max(0, 24 - hours) / 4, 2),
        "_lead": lead,
        "_items": items,
    }


def build_gallery(b: dict) -> None:
    lead = b["_lead"]
    gallery, seen_img, keys = [], set(), {}
    for i in [lead] + sorted(b["_items"], key=lead_key):
        for u in i.get("images", []):
            # та сама назва файлу = те саме фото, можливо іншого розміру: беремо не більше двох варіантів,
            # а з них images.dedupe_galleries лишить більший
            k = image_key(u)
            if u not in seen_img and keys.get(k, 0) < 2 and len(gallery) < MAX_IMAGES + 6:
                seen_img.add(u)
                keys[k] = keys.get(k, 0) + 1
                gallery.append({"u": u, "s": i["source"]})
    b["_gallery"] = gallery
    if not b["image"] and gallery:
        b["image"] = gallery[0]["u"]


def merge_events(groups: list[list[dict]], ai_cache: dict) -> list[list[dict]]:
    """Другий етап: зливаємо історії про одну подію, навіть якщо заголовки різні
    (наприклад, «стрілянина в Кракові» → «траур у Польщі» → «сім'ю стрільця знайшли мертвою»).
    1) кандидати: щонайменше два спільні рідкісні слова в англійських заголовках і схожість ≥ 0.2;
    2) ШІ підтверджує кожну пару («та сама подія?»), відповіді кешуються;
       без ШІ зливаємо лише дуже схожі пари (≥ 0.45)."""
    n = len(groups)
    sig = []
    for g in groups:
        tk: set[str] = set()
        for i in g:
            tk |= {t for t in tokens(i["en_title"], "en") if not t.isdigit() and len(t) >= 4}
        sig.append(tk)
    df: dict[str, int] = {}
    for tk in sig:
        for t in tk:
            df[t] = df.get(t, 0) + 1
    limit = max(3, int(n * 0.025))
    idf = {t: math.log((n + 1) / (c + 0.5)) for t, c in df.items()}
    rare_index: dict[str, list[int]] = {}
    for k, tk in enumerate(sig):
        for t in tk:
            if 2 <= df[t] <= limit:
                rare_index.setdefault(t, []).append(k)
    shared_cnt: dict[tuple[int, int], int] = {}
    for idx in rare_index.values():
        if len(idx) > 40:
            continue
        for a in range(len(idx)):
            for b in range(a + 1, len(idx)):
                shared_cnt[(idx[a], idx[b])] = shared_cnt.get((idx[a], idx[b]), 0) + 1
    w = lambda s: sum(idf[t] for t in s)  # noqa: E731
    cands = []
    for (a, b), c in shared_cnt.items():
        if c < 2:
            continue
        shared = {t for t in sig[a] & sig[b] if df[t] <= limit}
        v = w(shared) / max(1e-9, min(w(sig[a]), w(sig[b])))
        if v >= 0.2:
            cands.append((v, a, b))
    # спершу пари великих історій — саме вони на сайті, і їхні дублі найпомітніші й найдорожчі
    weight = [len({i["source"] for i in g}) for g in groups]
    cands.sort(key=lambda c: (-(weight[c[1]] + weight[c[2]]), -c[0]))

    def gkey(g):  # стабільний ключ групи — найперша публікація
        return min(g, key=lambda i: (i["time"], i["url"]))["url"]

    def label(g):
        titles = list(dict.fromkeys(i["en_title"] for i in g))[:2]
        return " / ".join(t[:160] for t in titles)

    pairs = []
    for v, a, b in cands[:700]:
        ka, kb = sorted((gkey(groups[a]), gkey(groups[b])))
        pk = hashlib.md5(f"{ka}|{kb}".encode()).hexdigest()[:16]
        pairs.append((pk, v, a, b))
    verdict = ai_writer.same_event([(pk, label(groups[a]), label(groups[b])) for pk, v, a, b in pairs], ai_cache, log)

    parent = list(range(n))
    size = [len(g) for g in groups]

    def root(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    merged_pairs = 0
    for pk, v, a, b in pairs:
        ok = verdict.get(pk)
        if ok is None:
            ok = v >= 0.45  # ШІ ще не відповів — лише дуже схожі
        if not ok:
            continue
        ra, rb = root(a), root(b)
        if ra == rb or size[ra] + size[rb] > 80:
            continue
        parent[rb] = ra
        size[ra] += size[rb]
        merged_pairs += 1
    out: dict[int, list[dict]] = {}
    for k, g in enumerate(groups):
        out.setdefault(root(k), []).extend(g)
    return list(out.values())


def verify_sections(bases: list[dict], ai_cache: dict) -> None:
    """Друга перевірка ШІ: чи тема розділу — ГОЛОВНА тема новини. Перевіряємо лише тих,
    хто претендує на місце в розділі (до 25 у кожному регіоні); відхилені вилітають з розділу."""
    stories_ai = ai_cache.get("stories", {})
    for _ in range(3):  # після відхилення в топ піднімаються нові — перевіряємо й їх
        checks, seen = [], set()
        known = ai_cache.get("ver", {})
        for t in TOPICS:
            for r in (["world"] if t in WORLD_ONLY else REGION_IDS):
                n = 0
                for b in bases:
                    if t not in b["topics"] or r not in b["cats"]:
                        continue
                    k = f"{b['id']}:{t}"
                    if known.get(k) is False:
                        continue
                    n += 1
                    if k not in known and k not in seen:
                        seen.add(k)
                        lead = b["_lead"]
                        ai_lead = stories_ai.get(b["id"], {}).get("a", {}).get("lead", "")
                        text = f"{lead['en_title']} — {ai_lead or (lead.get('summary') or '')[:250]}"
                        checks.append((k, t, " ".join(text.split())))
                    if n >= PER_SECTION + 10:
                        break
        if not checks:
            break
        verdict = ai_writer.verify_topics(checks, ai_cache, log)
        if not any(k in verdict for k, _, _ in checks):
            break  # ШІ недоступний — лишаємо як є
    known = ai_cache.get("ver", {})
    for b in bases:
        b["topics"] = [t for t in b["topics"] if known.get(f"{b['id']}:{t}") is not False]


def inherit_ids(bases: list[dict], ai_cache: dict) -> None:
    """Стабільні номери: історія успадковує номер попередньої, з якою має спільні публікації.
    Так готовий текст ШІ, розділи й перевірки не губляться і ліміт ШІ не витрачається вдруге,
    коли до історії додаються публікації або дві історії зливаються."""
    prev: dict = ai_cache.get("urlid", {})
    taken: set[str] = set()
    for b in sorted(bases, key=lambda b: -len(b["_items"])):  # спершу більші — вони «головніші»
        votes: dict[str, int] = {}
        for i in b["_items"]:
            pid = prev.get(i["url"])
            if pid:
                votes[pid] = votes.get(pid, 0) + 1
        if votes:
            pid, n = max(votes.items(), key=lambda kv: (kv[1], kv[0]))
            if pid not in taken and n >= max(1, len(b["_items"]) // 3):
                b["id"] = pid
                b["color"] = PALETTE[int(pid, 16) % len(PALETTE)]
        taken.add(b["id"])
    ai_cache["urlid"] = {i["url"]: b["id"] for b in bases for i in b["_items"]}


FRESH_WINDOW_H = 3  # «Популярне»: якщо за 3 години туди нічого не потрапило — додаємо найпопулярнішу з цих годин


def popular_pick(pool: list[dict], limit: int, now: datetime) -> list[dict]:
    """«Популярне» (рішення користувача): найпопулярніші limit новин. Якщо з якогось 3-годинного проміжку
    (за часом першої появи) серед них немає жодної — додаємо найпопулярнішу з цього проміжку замість
    найменш популярної, що не єдина у своєму проміжку. Так стрічка освіжається, а популярне не витісняється.
    pool — уже за рейтингом."""
    def win(b: dict) -> int:
        return int((now - datetime.fromisoformat(b.get("first") or b["time"])).total_seconds() / 3600 // FRESH_WINDOW_H)

    picked = pool[:limit]
    for k in range(int(24 / FRESH_WINDOW_H)):  # від найсвіжішого проміжку
        if any(win(b) == k for b in picked):
            continue
        cand = next((b for b in pool if win(b) == k and b not in picked), None)
        if cand is None:
            continue  # у ці години новин не було
        counts: dict[int, int] = {}
        for b in picked:
            counts[win(b)] = counts.get(win(b), 0) + 1
        victim = next((b for b in reversed(picked) if counts[win(b)] > 1), None)
        if victim is None:
            break
        picked.remove(victim)
        picked.append(cand)
    picked.sort(key=lambda b: -b["score"])
    return picked


def select_shown(bases: list[dict], limit: int = PER_SECTION, ready: set[str] | None = None,
                 fallback: bool = True) -> list[dict]:
    """Топ за рейтингом у кожному «розділ × регіон» («Популярне» — див. popular_pick).
    ready — номери історій, для яких уже є текст ШІ: на сайт ідуть лише вони;
    історії без тексту додаються, тільки якщо fallback (ШІ сьогодні недоступний) — щоб сайт не спорожнів.
    Кожній історії записує b["pop"] — регіони, в «Популярному» яких вона стоїть (сайт показує саме їх)."""
    now = datetime.now(timezone.utc)
    keep: set[str] = set()
    for b in bases:
        b["pop"] = []
        b["_rank"] = 999  # найкраще місце історії в будь-якому розділі: ШІ пише спершу 1-ші місця всіх розділів, потім 2-гі…
    for t in TOPIC_IDS:
        for r in (["world"] if t in WORLD_ONLY else REGION_IDS):
            pool = [b for b in bases if r in b["cats"] and (t == "popular" or t in b["topics"])]  # уже за рейтингом
            if ready is not None:
                with_text = [b for b in pool if b["id"] in ready]
                pool = with_text + ([b for b in pool if b["id"] not in ready] if fallback else [])
            chosen = popular_pick(pool, limit, now) if t == "popular" else pool[:limit]
            for pos, b in enumerate(chosen):
                b["_rank"] = min(b["_rank"], pos)
                keep.add(b["id"])
                if t == "popular":
                    b["pop"].append(r)
    return [b for b in bases if b["id"] in keep]


def ui_lang(code: str) -> str:
    return {"zh-TW": "zh-Hant"}.get(code, code)


SITE_URL = "https://kolonews.github.io"
SHARE_KEEP = timedelta(days=7)  # скільки днів працюють посилання, якими поділилися
SHARE_TPL = """<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} — Коло Новин</title>
<meta name="description" content="{desc}">
<meta property="og:type" content="article">
<meta property="og:site_name" content="Коло Новин">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{desc}">
<meta property="og:image" content="{image}">
<meta property="og:url" content="{url}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{title}">
<meta name="twitter:description" content="{desc}">
<meta name="twitter:image" content="{image}">
<link rel="canonical" href="{url}">
<meta http-equiv="refresh" content="0; url={target}">
<script>location.replace({target_js});</script>
</head><body style="background:#0c0e12;color:#eee;font:16px system-ui;padding:24px">
<a href="{target}" style="color:#eee">{title}</a>
</body></html>
"""


def write_share_pages(stories: list[dict], L: str, now: datetime) -> None:
    """Сторінки для поширення: data/s/<мова>/<id>.html — з заголовком, описом і фото (прев'ю в WhatsApp,
    Telegram, Facebook тощо), які одразу відкривають новину на сайті. Живуть SHARE_KEEP днів."""
    sdir = DATA / "s" / L
    sdir.mkdir(parents=True, exist_ok=True)
    for st in stories:
        topic = (st.get("topics") or ["popular"])[0]
        target = f"../../#{topic}/world/{st['id']}"
        img = st.get("image") or ""
        if not img.startswith("https://"):
            img = f"{SITE_URL}/assets/icon-512.png"
        desc = re.sub(r"\s+", " ", st.get("summary") or "").strip()
        if len(desc) > 200:
            desc = desc[:197].rsplit(" ", 1)[0] + "…"
        e = lambda x: html.escape(x, quote=True)
        page = SHARE_TPL.format(lang=L, title=e(st["title"]), desc=e(desc), image=e(img),
                                url=e(f"{SITE_URL}/s/{L}/{st['id']}.html"), target=e(target),
                                target_js=json.dumps(target).replace("<", "\\u003c"))
        (sdir / f"{st['id']}.html").write_text(page, "utf-8")
    # старі сторінки (понад SHARE_KEEP) прибираємо; якщо історії вже немає — сайт покаже «новина недоступна»
    limit = now.timestamp() - SHARE_KEEP.total_seconds()
    for old in sdir.glob("*.html"):
        if old.stat().st_mtime < limit:
            old.unlink()


RU_AI = re.compile(r"(?<![А-Яа-яЁёІіЇїЄєҐґ])(?:ШІ|ІІ|Ші|Іі)(?![А-Яа-яЁёІіЇїЄєҐґ])")


def render_language(bases: list[dict], L: str, tr: Translator, ai: dict) -> tuple[list[dict], list[dict]]:
    """Готує історії для мови L.
    Текст: від ШІ (написаний українською, перекладений Google), а якщо його ще немає —
    короткий опис видання (оригінал цією мовою або переклад).
    Джерела — лише назва, заголовок і посилання."""
    plan = []
    need: dict[str, list[str]] = {}
    for b in bases:
        native = [i for i in b["_items"] if i["lang"] == L]
        lead = central(native) if native else b["_lead"]
        srcs = b["_items"][:MAX_SOURCES]
        longest = max(native or b["_items"], key=lambda i: len(i["text"]))
        a = ai.get(b["id"], {}).get("a")
        plan.append((b, lead, bool(native), srcs, longest, a))
        if a:
            if L != "uk":
                need.setdefault("uk", []).extend([a["title"], a["lead"], *a["body"], *a["points"]])
        else:
            if not native:
                need.setdefault(lead["lang"], []).extend([lead["title"], lead["summary"]])
            if longest["lang"] != L:
                need.setdefault(longest["lang"], []).append(longest["text"])
        for i in srcs:
            if i["lang"] != L:
                need.setdefault(i["lang"], []).append(i["title"])
    done: dict[str, dict[str, str | None]] = {sl: tr.translate(texts, sl, L) for sl, texts in need.items()}
    if L == "ru":  # Google перекладає українське «ШІ» як «ІІ» (українськими літерами) — має бути «ИИ»
        for tr_map in done.values():
            for k, v in tr_map.items():
                if v:
                    tr_map[k] = RU_AI.sub("ИИ", v)

    def t(i_lang: str, text: str) -> str | None:
        if not text:
            return ""
        return text if i_lang == L else done.get(i_lang, {}).get(text)

    stories, details = [], []
    for b, lead, native, srcs, longest, a in plan:
        story = {k: v for k, v in b.items() if not k.startswith("_")}
        detail_extra: dict = {}
        ai_ok = False
        if a:
            parts = [t("uk", a["title"]), t("uk", a["lead"])] + [t("uk", p) for p in a["body"]] + [t("uk", p) for p in a["points"]]
            if all(parts):
                ai_ok = True
                nb = len(a["body"])
                story.update(title=parts[0], summary=parts[1], ai=True)
                detail_extra = {"ai": {"lead": parts[1], "body": parts[2:2 + nb], "points": parts[2 + nb:]}}
                if L != "uk":
                    story["aiTr"] = True  # перекладено з української
        if not ai_ok:
            # якщо переклад не вдався — краще оригінал, ніж порожньо
            long_text = t(longest["lang"], longest["text"]) or (lead["text"] if lead["lang"] == L else "") or longest["text"] or ""
            if native:
                story.update(title=lead["title"], summary=lead["summary"])
            else:
                title, summary = t(lead["lang"], lead["title"]), t(lead["lang"], lead["summary"])
                ok = bool(title) and summary is not None
                story.update(
                    title=title if ok else lead["title"],
                    summary=summary if ok else lead["summary"],
                    orig={"lang": ui_lang(lead["lang"]), "title": lead["title"], "summary": lead["summary"], "text": longest["text"]},
                    tr=ok,
                )
                if not ok:
                    long_text = longest["text"]
            detail_extra = {"text": long_text}
        story["names"] = list(dict.fromkeys(i["source"] for i in srcs))
        stories.append(story)

        sources = [{
            "name": i["source"], "url": i["url"], "time": i["time"].isoformat(), "lang": ui_lang(i["lang"]),
            "title": (t(i["lang"], i["title"]) or i["title"]) if i["lang"] != L else i["title"],
        } for i in srcs]
        detail = {k: v for k, v in story.items() if k != "names"}
        detail.update(detail_extra, images=b["_gallery"][:MAX_IMAGES], sources=sources)
        details.append(detail)
    return stories, details


# ---------------------------------------------------------------- опис і фото зі сторінки статті
# Беремо лише те, що видання самі публікують для поширення (og:image, og:description),
# а не весь текст статті — він захищений авторським правом.

def meta_tag(page: str, names: tuple[str, ...]) -> str:
    for n in names:
        n = re.escape(n)
        for rx in (
            rf"<meta[^>]+(?:property|name)=[\"']{n}[\"'][^>]*?content=\"([^\"]*)\"",
            rf"<meta[^>]+(?:property|name)=[\"']{n}[\"'][^>]*?content='([^']*)'",
            rf"<meta[^>]+content=\"([^\"]*)\"[^>]*?(?:property|name)=[\"']{n}[\"']",
            rf"<meta[^>]+content='([^']*)'[^>]*?(?:property|name)=[\"']{n}[\"']",
        ):
            m = re.search(rx, page, re.I)
            if m and m.group(1).strip():
                return html.unescape(m.group(1)).strip()
    return ""


P_RE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.S | re.I)
JUNK_RE = re.compile(r"cookie|subscribe|newsletter|©|all rights reserved|javascript|підпиш|підписат|реклам|подпис|реклам|订阅|版权", re.I)


def article_text(page: str) -> str:
    """Текст статті — лише як матеріал для ШІ (на сайті не показується)."""
    m = re.search(r"<article\b.*?</article>", page, re.S | re.I)
    scope = m.group(0) if m and len(m.group(0)) > 1500 else page
    scope = re.sub(r"<(script|style|noscript|figure|figcaption|aside|nav|footer|form|header)\b.*?</\1>", " ", scope, flags=re.S | re.I)
    paras, total = [], 0
    for p in P_RE.findall(scope):
        t = clean(p)
        if len(t) < 60 or JUNK_RE.search(t):
            continue
        paras.append(t)
        total += len(t)
        if total > 4000:
            break
    return "\n".join(paras)[:4000]


def page_meta(url: str) -> dict:
    try:
        page = http_get(url, timeout=10, limit=800_000).decode("utf-8", "ignore")
    except Exception:
        return {"i": "", "d": "", "t": "", "err": 1}
    return {
        "i": meta_tag(page, ("og:image", "twitter:image", "twitter:image:src")),
        "d": clean(meta_tag(page, ("og:description", "description", "twitter:description"))),
        "t": article_text(page),
    }


def enrich(items: list[dict], cache: dict) -> None:
    """Для кожної новини: фото й опис зі сторінки статті (з кешем)."""
    need = [i["url"] for i in items if i["url"] not in cache or cache[i["url"]].get("err") or "t" not in cache[i["url"]]][:META_LOOKUPS]
    if need:
        with cf.ThreadPoolExecutor(16) as ex:
            for url, meta in zip(need, ex.map(page_meta, need)):
                cache[url] = meta
    for i in items:
        meta = cache.get(i["url"], {})
        og_img = better_image(meta.get("i") or "")
        i["images"] = [u for u in dict.fromkeys([i["image"], og_img]) if u]
        if not i["image"] and og_img:
            i["image"] = og_img
        desc = meta.get("d") or ""
        # беремо довший з двох описів (RSS чи сторінка), якщо він не повторює заголовок
        text = desc if len(desc) > len(i["full"]) and desc.lower() != i["title"].lower() else i["full"]
        i["text"] = shorten(text, TEXT_LIMIT)
        i["article"] = meta.get("t") or ""
        if not i["summary"] and i["text"]:
            i["summary"] = shorten(i["text"])


def image_key(url: str) -> str:
    # одне й те саме фото в різних розмірах має однакову назву файлу
    name = urllib.parse.urlparse(url).path.rsplit("/", 1)[-1].lower()
    return re.sub(r"^\d+x\d+[-_]|[-_]\d+x\d+(?=\.)", "", name) or url


# ---------------------------------------------------------------- головне

def main() -> int:
    started = time.time()
    now = datetime.now(timezone.utc)
    DATA.mkdir(exist_ok=True)
    try:
        meta_cache = json.loads(META_CACHE_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        meta_cache = {}
    tr = Translator(DATA / "translations.json")

    # 1. завантажуємо всі стрічки всіх мов
    jobs = [(lang, f) for lang, feeds in FEEDS.items() for f in feeds]
    prio = {}
    for lang, feeds in FEEDS.items():
        for idx, (name, _, _) in enumerate(feeds):
            prio.setdefault(name, idx)
    items, errors, seen = [], [], set()
    with cf.ThreadPoolExecutor(16) as ex:
        for lang, got, err in ex.map(lambda j: fetch_one(*j), jobs):
            if err:
                errors.append(err)
            for it in got:
                if now - it["time"] > WINDOW or it["time"] - now > timedelta(hours=2) or it["url"] in seen:
                    continue
                seen.add(it["url"])
                it["lang"] = "zh-TW" if "trad" in it["hints"] else lang
                it["prio"] = prio.get(it["source"], 99)
                items.append(it)
    log(f"Новин за 24 год з усіх джерел: {len(items)}")

    # 2. англійські заголовки — щоб знайти однакові події різними мовами
    by_lang: dict[str, list[dict]] = {}
    for it in items:
        by_lang.setdefault(it["lang"], []).append(it)
    for sl, group in by_lang.items():
        res = tr.translate([i["title"] for i in group], sl, "en")
        for i in group:
            i["en_title"] = res.get(i["title"]) or i["title"]

    # 3. групуємо, рахуємо категорії, теми й рейтинг
    try:
        ai_cache = json.loads(AI_CACHE_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        ai_cache = {}
    groups = cluster(items)
    events = merge_events(groups, ai_cache)
    log(f"Об'єднання подій: {len(groups)} груп → {len(events)} історій")
    bases = [build_base(g, now) for g in events]
    # старші за 24 год лишаються лише великі події (≥ BIG_SOURCES видань)
    bases = [b for b in bases if b["long"] or now - datetime.fromisoformat(b["time"]) <= SHOW_WINDOW]
    inherit_ids(bases, ai_cache)
    bases.sort(key=lambda s: s["score"], reverse=True)
    # розділи й регіони визначає ШІ (точніше за ключові слова); без ШІ — ключові слова
    ai_writer.classify(bases[:300], ai_cache, log)  # лише найрейтинговіші — решта на сайт однаково не потрапить
    cls = ai_cache.get("cls", {})
    for b in bases:
        c = cls.get(b["id"])
        if c is not None:
            b["topics"] = [t for t in c["t"] if t in TOPICS]  # порядок ШІ: перший — головний розділ
            b["cats"] = ["world"] + [r for r in REGION_IDS if r in c["r"]]
    verify_sections(bases, ai_cache)
    # кожна новина — лише в ОДНОМУ розділі (головному); «Популярне» показує всі новини
    for b in bases:
        b["topics"] = b["topics"][:1]
    # дрібний кримінал (лише одне видання — зазвичай місцеві випадки) на сайт не йде взагалі (рішення користувача)
    all_bases = bases  # повний список — для очищення кешів (щоб не розкладати прибрані історії щоразу заново)
    bases = [b for b in bases if not (b["topics"] == ["crime"] and b["sourceCount"] < 2)]
    log(f"Прибрано дрібного кримінального (1 джерело): {len(all_bases) - len(bases)}")
    # кандидати: топ-20 у кожному розділі — ШІ пише для них тексти, а на сайт ідуть топ-15 з готовим текстом
    shown = select_shown(bases, limit=PER_SECTION + 5)
    log(f"Історій усього: {len(bases)}, на сайті (топ-{PER_SECTION} у кожному розділі): {len(shown)}")

    # 4. опис, фото й текст статей — лише для історій, що на сайті
    shown_items = [i for b in shown for i in b["_items"]]
    enrich(shown_items, meta_cache)
    try:
        img_cache = json.loads(IMG_CACHE_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        img_cache = {}
    for b in shown:
        build_gallery(b)
    images.dedupe_galleries([b["_gallery"] for b in shown], img_cache)
    # фото з надрукованим текстом прибираємо з галереї (якщо таке фото єдине — лишаємо його).
    # Картки-«поширення» (meduza.io/imgly/share, og-image тощо) розпізнаємо за адресою — без ШІ.
    txt = ai_cache.setdefault("txt", {})
    for b in shown:
        for im in b["_gallery"]:
            if TEXT_CARD_RE.search(im["u"]):
                txt[im["u"]] = True
    # спершу головні (перші) фото всіх історій — вони на картках; потім ще по два з галерей
    need = [b["_gallery"][0]["u"] for b in shown if b["_gallery"] and b["_gallery"][0]["u"] not in txt]
    need += [im["u"] for b in shown for im in b["_gallery"][1:3] if im["u"] not in txt]
    if need and ai_writer.api_key():
        ai_writer.image_text_flags(images.thumbnails(list(dict.fromkeys(need))[:16]), ai_cache, log)
    used_covers: set[str] = set()  # одне фото — обкладинка лише однієї новини (найрейтинговішої); shown — за рейтингом
    for b in shown:
        g = b["_gallery"]
        clean = [im for im in g if not txt.get(im["u"])]
        g[:] = clean if clean else g[:1]
        if len(g) > 1 and g[0]["u"] in used_covers:
            other = next((im for im in g if im["u"] not in used_covers), None)
            if other is not None:
                g.remove(other)
                g.insert(0, other)
        if g and g[0]["u"] in used_covers:
            g.pop(0)  # те саме (часто загальне) фото вже є в іншій новині — краще без нього
        for im in g:  # лишилось єдине фото з текстом — сайт покаже його цілим, без обрізання
            if txt.get(im["u"]):
                im["t"] = 1
        b["image"] = g[0]["u"] if g else ""
        if g:
            used_covers.add(g[0]["u"])
        b["imageText"] = bool(g and txt.get(g[0]["u"]))
        b["imageSmall"] = bool(g and g[0].get("sm"))  # мале фото: сайт не розтягує його

    # 5. текст від ШІ (безкоштовний Gemini)
    ai_writer.run(shown, ai_cache, log)
    ai_stories = ai_cache.get("stories", {})
    ready = {b["id"] for b in shown if b["id"] in ai_stories}
    ai_up = ai_writer.available(ai_cache)
    shown = select_shown(shown, ready=ready, fallback=not ai_up)
    no_text = sum(1 for b in shown if b["id"] not in ready)
    prev_shown = set(ai_cache.get("prev_shown", []))
    if prev_shown:
        fresh_ids = [b["id"] for b in shown if b["id"] not in prev_shown]
        log(f"Замір: нових історій на сайті з минулого оновлення: {len(fresh_ids)}")
    ai_cache["prev_shown"] = [b["id"] for b in shown]
    log(f"На сайті: {len(shown)} історій, з них без тексту ШІ: {no_text}" + ("" if ai_up else " (ШІ сьогодні недоступний — показано описи видань)"))

    # 6. для кожної мови сайту
    names = sorted({n for feeds in FEEDS.values() for n, _, _ in feeds})
    # захист від злиття різних подій: якщо заголовок (текст ШІ) не про ці джерела — новину не показуємо,
    # а текст ШІ стираємо, щоб написати заново з правильних джерел (лише раз; лише для ≥3 джерел)
    import qa
    en_stories, en_details = render_language(shown, "en", tr, ai_stories)
    det_by = {d["id"]: d for d in en_details}
    rewritten = ai_cache.setdefault("rw", {})
    bad = set()
    for st in en_stories:
        if st.get("ai") and st["sourceCount"] >= 3 and qa.title_mismatch(
                st["title"], [x.get("title", "") for x in det_by.get(st["id"], {}).get("sources", [])]):
            bad.add(st["id"])
            if st["id"] not in rewritten:
                rewritten[st["id"]] = now.isoformat()
                ai_stories.pop(st["id"], None)
    if bad:
        log(f"Текст не відповідає джерелам (прибрано, буде переписано): {len(bad)}")
        shown = [b for b in shown if b["id"] not in bad]
    for L in SITE_LANGS:
        stories, details = render_language(shown, L, tr, ai_stories)
        out = {"lang": L, "generated": now.isoformat(), "sources": names, "perSection": PER_SECTION, "stories": stories}
        # окремий файл на кожну історію: data/<мова>/<id>.json (відкривається на сторінці новини)
        ddir = DATA / L
        ddir.mkdir(exist_ok=True)
        keep = set()
        for d in details:
            f = ddir / f"{d['id']}.json"
            keep.add(f.name)
            f.write_text(json.dumps(d, ensure_ascii=False, separators=(",", ":")), "utf-8")
        for old in ddir.glob("*.json"):
            if old.name not in keep:
                old.unlink()
        tmp = DATA / f"{L}.json.tmp"
        tmp.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), "utf-8")
        tmp.replace(DATA / f"{L}.json")
        write_share_pages(stories, L, now)
        n_ai = sum(1 for s in stories if s.get("ai"))
        log(f"[{L}] історій: {len(stories)}, з текстом ШІ: {n_ai}")

    all_ids = {b['id'] for b in all_bases}  # історії ще в межах 24 годин
    bases = shown
    counts = {t: sum(1 for s in shown if t == "popular" or t in s["topics"]) for t in TOPIC_IDS}
    log(f"На сайті за розділами: {counts}")
    log(f"Запитів до перекладача: {tr.requests}, невдалих: {tr.failed}")
    tr.save()
    urls = {i["url"] for i in items}
    meta_cache = {u: m for u, m in meta_cache.items() if u in urls}  # лише для поточних новин
    ai_writer.prune(ai_cache, all_ids)  # тексти ШІ тримаємо, поки історія свіжа
    AI_CACHE_FILE.write_text(json.dumps(ai_cache, ensure_ascii=False, separators=(",", ":")), "utf-8")
    # розміри фото тримаємо й для відкинутих варіантів (менших, дублів) — щоб не завантажувати їх щоразу
    gallery_urls = {im["u"] for b in shown for im in b.get("_gallery", [])} | {u for i in items for u in i.get("images", [])}
    img_cache = {u: v for u, v in img_cache.items() if u in gallery_urls or u in urls}
    IMG_CACHE_FILE.write_text(json.dumps(img_cache, separators=(",", ":")), "utf-8")
    META_CACHE_FILE.write_text(json.dumps(meta_cache, ensure_ascii=False, separators=(",", ":")), "utf-8")
    old_og = DATA / "og_cache.json"
    if old_og.exists():
        old_og.unlink()
    for e in errors:
        log("Не вдалося завантажити:", e)
    # автоперевірка якості готового сайту (фото, тексти, мова, дублі, розділи) — підсумок у журналі
    try:
        import qa
        lists, details = qa.load(False)
        qa.report(qa.check(lists, details, img_cache), log)
    except Exception as e:  # перевірка не повинна зупиняти оновлення сайту
        log(f"Перевірка якості не вдалася: {e}")
    log(f"Готово за {time.time() - started:.1f} с")
    return 0


if __name__ == "__main__":
    sys.exit(main())
