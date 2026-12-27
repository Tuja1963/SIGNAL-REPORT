
import html
import json
import os
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

ROCKSTAR_API = "https://graph.rockstargames.com/"
ROCKSTAR_QUERY = """query NewswireList($locale: String!, $limit: Int) {
    posts(locale: $locale, limit: $limit) {
        results { id: id_hash url title created }
    }
}"""

PRIMARY_SOURCE = (
    "GTA BOOM",
    "https://www.gtaboom.com/gta-online-weekly-updates",
)
FALLBACK_SOURCE = (
    "GTABase",
    "https://www.gtabase.com/gta-online/weekly-update-bonuses-discounts",
)

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; SIGNAL-REPORT/1.0)"}
TIMEZONE = ZoneInfo("Europe/Berlin")
TIMEOUT = 25
MAX_ITEMS = 12  # Höchstzahl insgesamt pro Bericht
MAX_BLOCK_CHARS = 450  # Lange Sammeltexte werden nicht als Einzelmeldung ausgegeben
ROCKSTAR_MAX_POSTS = 250

MYMEMORY_API = "https://api.mymemory.translated.net/get"
MAX_TRANSLATION_BYTES = 500
MAX_TRANSLATION_CHARS = 4500
TRANSLATION_TIMEOUT = 15

# Confirmed holiday rotations; the end date is exclusive.
SPECIAL_WEEK_WINDOWS = (
    (date(2026, 12, 23), date(2026, 12, 30)),
    (date(2026, 12, 30), date(2027, 1, 7)),
)

PREVIEW_HEADINGS = {
    "announced boosts",
    "announced boost",
    "angekundigte boni",
    "vorab angekundigte boni",
    "upcoming bonuses",
}

CATEGORIES = {
    "💰 Boni und GTA$ / RP": (
        r"\b[2-9]\s*[x×]\b", r"gta\$", r"\brp\b",
        r"bonus", r"boosted payout", r"doppelt", r"dreifach"
    ),
    "🎁 Kostenlose Angebote": (
        r"\bfree\b", r"kostenlos", r"gratis", r"claim for free"
    ),
    "🏷️ Rabatte": (
        r"discount", r"rabatt", r"\d+\s*%\s*off", r"reduziert", r"sale"
    ),
    "🏎️ Fahrzeuge": (
        r"podium vehicle", r"prize ride", r"test ride",
        r"showroom", r"vehicle", r"fahrzeug", r"car meet"
    ),
    "🏁 Events und Herausforderungen": (
        r"challenge", r"event", r"mission", r"heist",
        r"rennen", r"herausforderung", r"rotation"
    ),
}


def clean(value):
    return re.sub(r"\s+", " ", value or "").strip()


def normalize(value):
    value = re.sub(r"[^\w\s]", " ", clean(value).lower())
    return re.sub(r"\s+", " ", value).strip()


def split_translation_segments(text):
    """Teilt einen einzelnen Absatz nur dann auf, wenn die API-Grenze es verlangt."""
    if len(text.encode("utf-8")) <= MAX_TRANSLATION_BYTES:
        return [text]

    # MyMemory erlaubt maximal 500 Bytes je Segment. Bei langen Absätzen
    # werden einzelne Sätze getrennt; überlange Sätze zusätzlich an Wortgrenzen.
    sentences = re.split(r"(?<=[.!?])\s+", text)
    segments = []
    for sentence in sentences:
        words = sentence.split()
        current = ""
        for word in words:
            candidate = f"{current} {word}".strip()
            if len(candidate.encode("utf-8")) <= MAX_TRANSLATION_BYTES:
                current = candidate
            else:
                if current:
                    segments.append(current)
                current = word
        if current:
            segments.append(current)
    return segments



def load_translation_cache(path="translation_cache.json"):
    """Lädt bereits übersetzte Texte aus dem von Actions wiederhergestellten Cache."""
    try:
        with open(path, "r", encoding="utf-8") as cache_file:
            data = json.load(cache_file)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def save_translation_cache(cache, path="translation_cache.json"):
    """Speichert erfolgreiche Übersetzungen für den nächsten Workflow-Lauf."""
    with open(path, "w", encoding="utf-8") as cache_file:
        json.dump(cache, cache_file, ensure_ascii=False, indent=2)


class TranslationError(RuntimeError):
    """Der Bericht darf ohne vollständige Übersetzung nicht ausgegeben werden."""


def translate_text(text, cache=None, budget=None):
    """Übersetzt einen einzelnen öffentlichen Meldungsabsatz von Englisch nach Deutsch."""
    original = clean(text)
    if not original:
        return original

    cache = cache if cache is not None else {}
    budget = budget if budget is not None else [0]
    if original in cache:
        return cache[original]

    segments = split_translation_segments(original)
    translated_segments = []

    for segment in segments:
        char_count = len(segment)
        if budget[0] + char_count > MAX_TRANSLATION_CHARS:
            raise TranslationError("Übersetzungskontingent für diesen Bericht erreicht.")

        try:
            response = requests.get(
                MYMEMORY_API,
                params={"q": segment, "langpair": "en|de", "mt": "1"},
                headers=HEADERS,
                timeout=TRANSLATION_TIMEOUT,
            )
            response.raise_for_status()
            payload = response.json()
            translated = payload.get("responseData", {}).get("translatedText", "")
            if payload.get("responseStatus") != 200 or not translated:
                raise ValueError("MyMemory lieferte keine gültige Übersetzung.")

            budget[0] += char_count
            translated_segments.append(clean(html.unescape(translated)))
        except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
            raise TranslationError(f"MyMemory-Übersetzung fehlgeschlagen: {exc}") from exc

    result = clean(" ".join(translated_segments))
    cache[original] = result or original
    return cache[original]


def weekly_window(now=None):
    """Liefert den bestätigten GTA-Online-Zeitraum für das angefragte Datum."""
    now = now or datetime.now(TIMEZONE)
    current_date = now.date()

    for start_date, end_date in SPECIAL_WEEK_WINDOWS:
        if start_date <= current_date < end_date:
            start = datetime.combine(start_date, datetime.min.time(), tzinfo=TIMEZONE)
            end = datetime.combine(end_date, datetime.min.time(), tzinfo=TIMEZONE)
            return start, end

    days_since_thursday = (now.weekday() - 3) % 7
    start = (now - timedelta(days=days_since_thursday)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return start, start + timedelta(days=7)


def parse_source_window(text, now=None):
    """Liest einen ausdrücklich genannten Datumsbereich aus dem Seitenanfang."""
    now = now or datetime.now(TIMEZONE)
    excerpt = clean(text)[:2500]

    # Der neue GTA-BOOM-Wochen-Hub kennzeichnet den Live-Inhalt ausdrücklich.
    # Er zeigt die aktuell verfügbaren Angebote und deren jeweiliges Ablaufdatum.
    if ("everything live in gta online right now" in excerpt.lower()
            and re.search(r"offers live until\s+[A-Z][a-z]+\s+\d{1,2},\s+\d{4}", excerpt, re.I)):
        return weekly_window(now)

    # GTABase kennzeichnet die täglich aktualisierte Übersichtsseite mit
    # einem datierten Titel, z. B. "GTA Online Weekly Update (December 24, 2026)".
    # Nur wenn dieses Datum exakt dem Abrufdatum entspricht, gilt die Seite
    # als aktuell; der gültige Zeitraum kommt weiterhin aus weekly_window().
    current_title = re.search(
        r"\bGTA Online Weekly Update\s*\(\s*([A-Z][a-z]+ \d{1,2}, \d{4})\s*\)",
        excerpt,
        re.IGNORECASE,
    )
    if current_title:
        try:
            title_date = datetime.strptime(
                current_title.group(1), "%B %d, %Y"
            ).date()
        except ValueError:
            title_date = None
        if title_date == now.date():
            return weekly_window(now)

    # Nur Datumsbereiche mit eindeutiger Wochen-Kennzeichnung akzeptieren.
    # Allgemeine Angebotsfristen sind keine Event-Woche.
    pattern = re.compile(
        r"\b(?:weekly update|event week|current event period)\s*[:：-]\s*"
        r"([A-Z][a-z]{2,8})\s+(\d{1,2}),?\s+(\d{4})"
        r"\s*(?:to|–|—|-)\s*"
        r"([A-Z][a-z]{2,8})\s+(\d{1,2}),?\s+(\d{4})\b",
        re.IGNORECASE,
    )

    for match in pattern.finditer(excerpt):
        month1, day1, year1, month2, day2, year2 = match.groups()
        try:
            start_date = datetime.strptime(
                f"{month1} {day1} {year1}", "%B %d %Y"
            ).date()
        except ValueError:
            try:
                start_date = datetime.strptime(
                    f"{month1} {day1} {year1}", "%b %d %Y"
                ).date()
            except ValueError:
                continue
        try:
            end_date = datetime.strptime(
                f"{month2} {day2} {year2}", "%B %d %Y"
            ).date()
        except ValueError:
            try:
                end_date = datetime.strptime(
                    f"{month2} {day2} {year2}", "%b %d %Y"
                ).date()
            except ValueError:
                continue

        # Quellen nennen den letzten aktiven Tag; intern ist das Ende exklusiv.
        end_exclusive = end_date + timedelta(days=1)
        if start_date <= now.date() < end_exclusive:
            return (
                datetime.combine(start_date, datetime.min.time(), tzinfo=TIMEZONE),
                datetime.combine(end_exclusive, datetime.min.time(), tzinfo=TIMEZONE),
            )

    return None

def parse_rockstar_date(value):
    if not value:
        return None
    for pattern in ("%m/%d/%y, %I:%M %p", "%m/%d/%Y, %I:%M %p"):
        try:
            return datetime.strptime(value, pattern)
        except ValueError:
            pass
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(TIMEZONE) if parsed.tzinfo else parsed
    except ValueError:
        return None


def is_gta_online_post(title, url=""):
    """Erkennt GTA-Online-Beiträge, ohne allgemeine GTA+- oder andere Spiel-News."""
    searchable = f"{title} {url}".lower()
    if re.search(r"red dead|grand theft auto\s*vi|\bgta\s*vi\b", searchable, re.I):
        return False
    return bool(re.search(r"grand theft auto online|\bgta(?:\s+|-)online\b", searchable, re.I))


def fetch_rockstar_posts():
    """Lädt einen ausreichend großen Newswire-Ausschnitt in einer Anfrage.

    Die Rockstar-Schnittstelle bietet für diese Abfrage keinen verlässlichen
    Offset-Mechanismus. Deshalb wird die gewünschte Trefferzahl über limit
    angefordert, statt Seitenzahlen zu simulieren.
    """
    response = requests.post(
        ROCKSTAR_API,
        json={
            "query": ROCKSTAR_QUERY,
            "variables": {
                "locale": "en_us",
                "limit": ROCKSTAR_MAX_POSTS,
            },
        },
        headers={**HEADERS, "Content-Type": "application/json"},
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    data = response.json()
    if data.get("errors"):
        raise RuntimeError(f"Rockstar GraphQL-Fehler: {data['errors']}")
    posts = data.get("data", {}).get("posts", {}).get("results")
    if not isinstance(posts, list):
        raise RuntimeError("Rockstar lieferte keine gültige Beitragsliste.")
    print(f"Rockstar Newswire: {len(posts)} Beiträge geladen (Limit {ROCKSTAR_MAX_POSTS})")
    return posts, response


def get_rockstar(now=None, window=None):
    """Liest Rockstar-Beiträge über die Newswire-API statt über die JS-Webseite."""
    now = now or datetime.now(TIMEZONE)
    start, end = window or weekly_window(now)
    print("Quelle wird gelesen: Rockstar Newswire (offizielle Schnittstelle)")
    try:
        posts, response = fetch_rockstar_posts()

        blocks = []
        relevant = 0
        for post in posts:
            title = clean(post.get("title"))
            url_path = post.get("url") or ""
            published = parse_rockstar_date(post.get("created"))
            if not title or not published or not (start.date() <= published.date() < end.date()):
                continue
            # Nur Beiträge übernehmen, die ausdrücklich GTA Online betreffen.
            # Ein bloßes "GTA+" reicht nicht: Das kann auch andere Meldungen erfassen.
            if not is_gta_online_post(title, url_path):
                continue

            url = url_path if url_path.startswith("http") else "https://www.rockstargames.com" + url_path
            relevant += 1
            blocks.append({
                "text": title,
                "context": ["Rockstar Newswire", title, published.strftime("%d.%m.%Y")],
                "preview": bool(re.search(
                    r"coming soon|coming this week|will be available|arrives next",
                    title, re.I
                )),
                "url": url,
            })

            # Artikeltext laden, damit konkrete Inhalte klassifiziert werden können.
            try:
                article = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
                article.raise_for_status()
                soup = BeautifulSoup(article.text, "html.parser")
                for node in soup.select("script, style, nav, footer, header, aside, noscript, form"):
                    node.decompose()
                root = soup.find("article") or soup.find("main") or soup
                article_headings = []
                for node in root.find_all(["h2", "h3", "p", "li"]):
                    value = clean(node.get_text(" ", strip=True))
                    if node.name in ("h2", "h3"):
                        level = int(node.name[1])
                        while article_headings and article_headings[-1][0] >= level:
                            article_headings.pop()
                        if value:
                            article_headings.append((level, value))
                        continue

                    if len(value) >= 12:
                        heading_context = [heading for _, heading in article_headings]
                        blocks.append({
                            "text": value,
                            "context": ["Rockstar Newswire", title, *heading_context],
                            "preview": False,
                            "url": url,
                        })
            except requests.RequestException as exc:
                print(f"Artikeltext nicht lesbar ({title}): {exc}")

        print(
            f"HTTP {response.status_code} | {len(posts)} Rockstar-Beiträge aus bis zu "
            f"einem begrenzten Abruf geprüft | "
            f"{relevant} GTA-Online-Beiträge im Zeitraum "
            f"{start:%d.%m.}–{(end - timedelta(days=1)):%d.%m.%Y}"
        )
        return {"name": "Rockstar Newswire", "blocks": blocks}
    except (requests.RequestException, ValueError, RuntimeError) as exc:
        print(f"Rockstar-Abruffehler: {exc}")
        return None


def get_page(name, url):
    print(f"Quelle wird gelesen: {name}")

    try:
        response = requests.get(
            url,
            headers=HEADERS,
            timeout=TIMEOUT
        )
        response.raise_for_status()

        soup = BeautifulSoup(response.text, "html.parser")

        for node in soup.select(
            "script, style, nav, footer, header, aside, noscript, form"
        ):
            node.decompose()

        root = (
            soup.find("main")
            or soup.find("article")
            or soup.find(attrs={"role": "main"})
            or soup.body
            or soup
        )
        page_window = parse_source_window(root.get_text(" ", strip=True)[:2500])

        headings = []
        blocks = []

        for node in root.find_all(
            ["h1", "h2", "h3", "h4", "h5", "p", "li"]
        ):
            if node.name == "p" and node.find_parent("li"):
                continue

            if node.name == "li" and node.find("li"):
                continue

            value = clean(node.get_text(" ", strip=True))

            if not value or len(value) < 3:
                continue

            if node.name.startswith("h"):
                level = int(node.name[1])

                while headings and headings[-1][0] >= level:
                    headings.pop()

                headings.append((level, value))
                continue

            context = [item[1] for item in headings]

            blocks.append({
                "text": value,
                "context": context,
                "preview": any(
                    normalize(h) in PREVIEW_HEADINGS
                    for h in context
                ),
            })

        print(
            f"HTTP {response.status_code} | "
            f"{len(blocks)} Textabschnitte"
        )

        if not blocks:
            print("Keine verwertbaren Textabschnitte gefunden.")
            return None

        return {"name": name, "blocks": blocks, "window": page_window}

    except requests.RequestException as exc:
        print(f"Abruffehler bei {name}: {exc}")

    except Exception as exc:
        print(f"Auslesefehler bei {name}: {exc}")

    return None


def get_weekly_source(fetch_page=None, now=None):
    """Nutzt nur Quellen, deren ausdrücklich genannter Zeitraum zur aktuellen Woche passt."""
    fetch_page = fetch_page or get_page
    expected_window = weekly_window(now)

    for name, url in (PRIMARY_SOURCE, FALLBACK_SOURCE):
        page = fetch_page(name, url)
        if not page:
            continue

        if page.get("window") == expected_window:
            print(f"{name}: Wochenzeitraum bestätigt.")
            return page

        print(
            f"{name}: Seite erreichbar, aber kein eindeutig passender "
            "Wochenzeitraum – Inhalte werden nicht übernommen."
        )

    print("Keine Quelle mit eindeutig bestätigtem aktuellem Wochenzeitraum gefunden.")
    return None


def is_editorial_noise(text):
    """Filtert Seiteneinleitungen, Sammeltexte, Navigationsreste und Abschnittstitel."""
    value = normalize(text)

    # Lange Seitenzusammenfassungen vermischen oft mehrere Wochen und Meldungen.
    # Konkrete Einzelmeldungen bleiben kurz genug und werden weiterhin geprüft.
    if len(clean(text)) > MAX_BLOCK_CHARS:
        return True

    # Sammeltexte mit mehreren Wochenangeboten sind keine einzelne Meldung.
    if re.search(r"\b(?:each week|every week|weekly challenge of each week|plus .* for .* deliveries)\b", value):
        return True

    if len(value) < 12:
        return True

    if "history" in value and (
        "weekly updates" in value or "weekly bonuses" in value
    ):
        return True

    noise_patterns = (
        r"^on this page\b",
        r"^here you can always stay up to date\b",
        r"^here you find the current gta\b",
        r"^this page is updated every week\b",
        r"^main info\b",
        r"^gta online weekly update$",
        r"^gta rp bonuses$",
        r"^in game discounts$",
        r"^showrooms test rides$",
        r"^other bonuses$",
        r"^weekly bonuses$",
        r"^announced boosts$",
        r"^kortz center heist primary targets$",
        r"^salvage yard robberies$",
        r"^premium race trials$",
        r"^gun van primary discounts$",
        r"^in our news section .* history .* weekly updates",
        r"^browse .* history .* weekly updates",
    )
    return any(re.search(pattern, value, re.IGNORECASE) for pattern in noise_patterns)


def classify(text, context):
    """Ordnet konkrete Angebotszeilen ein; Überschriften dürfen nichts erzwingen."""
    if is_editorial_noise(text):
        return None

    searchable = clean(text)

    for category, patterns in CATEGORIES.items():
        if any(
            re.search(pattern, searchable, re.IGNORECASE)
            for pattern in patterns
        ):
            return category

    return None


def is_preview_content(text):
    """Verhindert, dass redaktionelle Hinweise als Vorabmeldung erscheinen."""
    value = clean(text).lower()
    disclaimer_patterns = (
        r"individual dates? .* not confirmed",
        r"payout rates? .* not confirmed",
        r"dates? and .* not confirmed",
        r"not confirmed by rockstar",
        r"subject to change",
        r"details? .* (?:not|isn't|aren't) confirmed",
        r"keine .* bestätigt",
        r"nicht bestätigt",
    )
    return not any(re.search(pattern, value, re.IGNORECASE) for pattern in disclaimer_patterns)


def item_matches_week(text, window):
    """Schließt Meldungen aus, deren ausdrücklich genannter Zeitraum nicht zur Woche gehört."""
    start, end = window
    value = clean(text)
    month_names = (
        "January|February|March|April|May|June|July|August|September|October|November|December"
    )
    patterns = (
        rf"\b({month_names})\s+(\d{{1,2}})(?:,?\s+(\d{{4}}))?\s*(?:to|through|–|—|-)\s*(?:({month_names})\s+)?(\d{{1,2}})(?:,?\s+(\d{{4}}))?\b",
    )
    months = {name.lower(): number for number, name in enumerate(
        ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"), 1
    )}
    for pattern in patterns:
        match = re.search(pattern, value, re.IGNORECASE)
        if not match:
            continue
        month1, day1, year1, month2, day2, year2 = match.groups()
        month2 = month2 or month1
        y1 = int(year1) if year1 else start.year
        y2 = int(year2) if year2 else y1
        m1, m2 = months[month1.lower()], months[month2.lower()]
        if not year2 and (m2, int(day2)) < (m1, int(day1)):
            y2 += 1
        try:
            item_start = date(y1, m1, int(day1))
            item_end = date(y2, m2, int(day2))
        except ValueError:
            return False
        return item_start < end.date() and item_end >= start.date()

    # Auch Monatsankündigungen ohne Tageszahl erkennen (z. B. "available in January").
    month_match = re.search(
        rf"\b(?:in|during|from|starting|available in)\s+({month_names})"
        rf"(?:\s+(\d{{4}}))?\b",
        value,
        re.IGNORECASE,
    )
    if month_match:
        month_name, year_text = month_match.groups()
        month_number = months[month_name.lower()]
        year_number = int(year_text) if year_text else start.year
        if not year_text and month_number < start.month:
            year_number += 1
        month_start = date(year_number, month_number, 1)
        next_month = date(year_number + (month_number == 12), (month_number % 12) + 1, 1)
        return month_start < end.date() and next_month > start.date()

    return True


def clean_repeated_multipliers(text):
    """Entfernt direkt doppelt extrahierte Multiplikatoren wie '5x 5x'."""
    return re.sub(r"\b(\d+)\s*[x×](?:\s+\1\s*[x×])+\b", r"\1x", clean(text))


def duplicate_item_key(items, text, category):
    """Erkennt nahezu identische Meldungen, ohne unterschiedliche Zahlenwerte zu vermischen."""
    from difflib import SequenceMatcher

    candidate = normalize(text)
    numbers = re.findall(r"\d+(?:[.,]\d+)?\s*[x×%]?", candidate)
    for key, entry in items.items():
        if entry["category"] != category:
            continue
        existing_numbers = re.findall(r"\d+(?:[.,]\d+)?\s*[x×%]?", key)
        if numbers != existing_numbers:
            continue
        if SequenceMatcher(None, candidate, key).ratio() >= 0.90:
            return key
    return None


def is_current_source_block(source_name, block, window=None):
    """Schließt Vorschau-, Rückblick-, Monats- und fremde Wochenbereiche aus."""
    if source_name not in ("GTA BOOM", "GTABase"):
        return True

    context_items = block.get("context", [])
    context = " ".join(context_items)
    # Ohne Abschnittsüberschrift ist die Zuordnung nicht belastbar:
    # lieber eine Meldung weglassen als fremde Wochen/Monatsangebote ausgeben.
    if not context.strip():
        return False

    # Ein datierter Wochenupdate-Titel muss exakt zum aktiven Wochenfenster passen.
    # Ein mehrwöchiger Weihnachtsevent-Titel darf nicht als aktuelle Wochenrubrik
    # behandelt werden, nur weil sein Zeitraum die aktuelle Woche überlappt.
    if window:
        months = {
            name.lower(): number for number, name in enumerate(
                ("January", "February", "March", "April", "May", "June",
                 "July", "August", "September", "October", "November", "December"), 1
            )
        }
        range_pattern = re.compile(
            r"GTA Online Weekly Update\s*\(\s*"
            r"([A-Z][a-z]+)\s+(\d{1,2})(?:,?\s+(\d{4}))?\s*"
            r"(?:to|–|—|-)\s*"
            r"(?:([A-Z][a-z]+)\s+)?(\d{1,2})(?:,?\s+(\d{4}))?\s*\)",
            re.IGNORECASE,
        )
        for heading_item in context_items:
            match = range_pattern.search(heading_item)
            if not match:
                continue
            month1, day1, year1, month2, day2, year2 = match.groups()
            month2 = month2 or month1
            y1 = int(year1) if year1 else window[0].year
            y2 = int(year2) if year2 else y1
            m1, m2 = months.get(month1.lower()), months.get(month2.lower())
            if not m1 or not m2:
                return False
            if not year2 and (m2, int(day2)) < (m1, int(day1)):
                y2 += 1
            try:
                title_start = date(y1, m1, int(day1))
                title_end = date(y2, m2, int(day2))
            except ValueError:
                return False
            active_start = window[0].date()
            active_end_exclusive = window[1].date()
            # Ein übergreifender Event-Beitrag darf aktuelle Wochenangebote
            # enthalten. Die einzelnen Meldungen werden zusätzlich anhand
            # ihrer eigenen Datumsangaben durch item_matches_week geprüft.
            # Vorherige und erst künftig beginnende Rotationen bleiben draußen.
            if title_start >= active_end_exclusive or title_end < active_start:
                return False

    heading = normalize(context)
    excluded_sections = (
        "announced boosts", "announced boost", "angekundigte boni",
        "upcoming bonuses", "upcoming events", "next week",
        "gta monthly benefits", "gta members this month",
        "gta plus members this month", "gta monthly", "gta plus",
        "previous week", "last week", "past weeks",
        "previous rotation", "previous updates", "history",
        "archive", "archiv", "last month", "this month",
    )
    if any(section in heading for section in excluded_sections):
        return False

    text = normalize(block.get("text", ""))
    if ("gta members" in text or "gta plus members" in text) and (
        "free" in text or "benefit" in text or "gratis" in text
    ):
        return False

    return True


def collect(sources):
    items = {}
    preview = {}

    for source in sources:
        source_name = source["name"]

        # Jede Quelle wird gegen ihren eigenen bestätigten Zeitraum geprüft.
        source_window = source.get("window") or weekly_window()
        for block in source["blocks"]:
            section_ok = is_current_source_block(source_name, block, source_window)
            text = clean_repeated_multipliers(block["text"])
            # GTABase kürzt den Kartentitel "Pizza This..." ab.
            # Der vollständige Angebotsname steht im selben Wochenartikel:
            # Pizza Deliveries erhalten 5X GTA$ & RP.
            if source_name == "GTABase":
                text = re.sub(
                    r"^Pizza This\.{1,3}\s*",
                    "Pizza Deliveries ",
                    text,
                    count=1,
                    flags=re.IGNORECASE,
                )
            week_ok = item_matches_week(text, source_window)
            if not section_ok or not week_ok:
                continue
            key = normalize(text)

            if not key or len(key) < 5 or is_editorial_noise(text):
                continue

            if block["preview"] and is_preview_content(text):
                if key not in preview:
                    preview[key] = {
                        "text": text,
                        "sources": [],
                    }

                if source_name not in preview[key]["sources"]:
                    preview[key]["sources"].append(source_name)

            category = classify(text, block["context"])

            if not category:
                continue

            match_key = duplicate_item_key(items, text, category)
            item_key = match_key or key

            if item_key not in items:
                items[item_key] = {
                    "category": category,
                    "text": text,
                    "context": " > ".join(block["context"][-2:]),
                    "sources": [],
                }

            if source_name not in items[item_key]["sources"]:
                items[item_key]["sources"].append(source_name)

    return items, preview


def source_summary(sources, entries):
    """Fasst geprüfte Quellen zusammen und trennt offizielle von ergänzenden Meldungen."""
    checked = [source["name"] for source in sources]
    entries = list(entries)
    official_count = sum(
        "Rockstar Newswire" in entry.get("sources", [])
        for entry in entries
    )

    lines = ["QUELLENLAGE"]
    if "Rockstar Newswire" not in checked:
        lines.append("- Rockstar Newswire: nicht erreichbar; keine offizielle Gegenprüfung möglich.")
    elif official_count:
        lines.append(f"- Rockstar Newswire: {official_count} Meldungen offiziell bestätigt.")
    else:
        lines.append("- Rockstar Newswire: geprüft; keine passenden GTA-Online-Meldungen im Zeitraum gefunden.")

    for name in checked:
        if name == "Rockstar Newswire":
            continue
        unconfirmed_count = sum(
            name in entry.get("sources", [])
            and "Rockstar Newswire" not in entry.get("sources", [])
            for entry in entries
        )
        if unconfirmed_count:
            lines.append(
                f"- {name}: {unconfirmed_count} ergänzende Meldungen, "
                "nicht direkt von Rockstar bestätigt."
            )
        elif any(name in entry.get("sources", []) for entry in entries):
            lines.append(f"- {name}: ergänzend zur offiziellen Gegenprüfung herangezogen.")
        else:
            lines.append(f"- {name}: geprüft; keine zusätzlichen Meldungen übernommen.")
    return lines

def create_report(sources, now=None, translator=None, translation_cache=None):
    now = now or datetime.now(TIMEZONE)
    translation_cache = translation_cache if translation_cache is not None else {}
    translation_budget = [0]

    def german(value):
        if translator is not None:
            return translator(value)
        return translate_text(value, cache=translation_cache, budget=translation_budget)

    wednesday = now.weekday() == 2
    thursday = now.weekday() == 3

    if wednesday:
        title = "MITTWOCHSVORSCHAU"
    elif thursday:
        title = "DONNERSTAGSBERICHT"
    else:
        title = "LAGEBERICHT"

    lines = [
        "=" * 42,
        "SIGNAL-REPORT",
        title,
        "=" * 42,
        "",
        f"Stand: {now:%d.%m.%Y um %H:%M Uhr}",
        "",
    ]

    if not sources:
        lines += [
            "Keine Quelle konnte gelesen werden.",
        ]
        return "\n".join(lines)

    items, preview = collect(sources)

    if wednesday:
        lines += [
            "Nur ausdrücklich gekennzeichnete Vorabmeldungen.",
            "",
        ]

        if preview:
            for entry in list(preview.values())[:MAX_ITEMS]:
                lines += [
                    "- " + german(entry["text"]),
                    "",
                ]
        else:
            lines += [
                "Keine ausdrücklich gekennzeichneten "
                "Vorabmeldungen gefunden.",
                "",
            ]

    else:
        if not items:
            lines += ["Keine bestätigten neuen Meldungen.", ""]

        grouped = {category: [] for category in CATEGORIES}

        for entry in items.values():
            grouped[entry["category"]].append(entry)

        # Maximal 12 Meldungen im gesamten Bericht, nicht je Kategorie.
        remaining = MAX_ITEMS
        for category, entries in grouped.items():
            selected = entries[:remaining]
            if not selected:
                continue

            lines += [
                "-" * 42,
                category,
                "",
            ]

            for entry in selected:
                lines += [
                    "- " + german(entry["text"]),
                    "",
                ]

            remaining -= len(selected)
            if remaining <= 0:
                break

    lines += [""] + source_summary(
        sources,
        preview.values() if wednesday else items.values(),
    ) + [
        "",
        "-" * 42,
        "HINWEIS",
        "Automatische Auswertung: Inhalte können unvollständig sein.",
        "Rockstar-Angaben haben Vorrang. Andere Quellen dienen "
        "zur Ergänzung und Gegenprüfung.",
        "Meldungen werden sinngemäß ins Deutsche übersetzt. Bei Übersetzungsausfall wird kein Bericht ausgegeben.",
        "",
    ]

    return "\n".join(lines)


def split_discord_messages(text, limit=2000):
    """Teilt einen Bericht in Discord-konforme Nachrichten auf."""
    messages = []
    current = ""
    for line in text.splitlines():
        candidate = line if not current else current + "\n" + line
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            messages.append(current)
            current = ""
        while len(line) > limit:
            messages.append(line[:limit])
            line = line[limit:]
        current = line
    if current:
        messages.append(current)
    return messages


def send_to_discord(report, token, channel_id):
    """Veröffentlicht den Bericht im konfigurierten Discord-Kanal."""
    if not token or not channel_id:
        raise RuntimeError("DISCORD_TOKEN oder DISCORD_CHANNEL_ID fehlt.")

    url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
    headers = {
        "Authorization": f"Bot {token}",
        "Content-Type": "application/json",
    }
    for message in split_discord_messages(report):
        response = requests.post(
            url,
            headers=headers,
            json={"content": message, "allowed_mentions": {"parse": []}},
            timeout=TIMEOUT,
        )
        response.raise_for_status()
    print(f"Discord: Bericht in Kanal {channel_id} veröffentlicht.")


def main():
    print("SIGNAL-REPORT startet ...")

    sources = []

    weekly_source = get_weekly_source()
    if weekly_source:
        sources.append(weekly_source)

    # Nur ein ausdrücklich genannter und aktuell gültiger Zeitraum darf
    # die Rockstar-Auswertung steuern. Veraltete Seitenangaben werden ignoriert.
    rockstar = get_rockstar(window=weekly_source.get("window") if weekly_source else None)
    if rockstar:
        sources.append(rockstar)

    print("\nBericht wird erstellt ...\n")
    cache_path = os.environ.get("LS_TRANSLATION_CACHE", "translation_cache.json")
    translation_cache = load_translation_cache(cache_path)
    try:
        report = create_report(sources, translation_cache=translation_cache)
    except TranslationError as exc:
        print(f"BERICHT NICHT AUSGEGEBEN: {exc}")
        print("Es wurde kein unvollständig übersetzter Bericht erstellt.")
        return
    finally:
        save_translation_cache(translation_cache, cache_path)
    print(report)

    # Push-Läufe dienen der Entwicklung und dürfen keinen Bericht veröffentlichen.
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    if event_name in ("schedule", "workflow_dispatch"):
        if sources:
            today = datetime.now(TIMEZONE).strftime("%Y-%m-%d")
            marker_path = ".signal-report-sent"
            try:
                with open(marker_path, "r", encoding="utf-8") as marker:
                    last_sent = marker.read().strip()
            except OSError:
                last_sent = ""

            if last_sent == today:
                print("Discord-Versand übersprungen: heutiger Bericht wurde bereits veröffentlicht.")
            else:
                send_to_discord(
                    report,
                    os.environ.get("DISCORD_TOKEN"),
                    os.environ.get("DISCORD_CHANNEL_ID"),
                )
                # Erst nach vollständig erfolgreichem Versand markieren.
                with open(marker_path, "w", encoding="utf-8") as marker:
                    marker.write(today)
        else:
            print("Discord-Versand übersprungen: keine Quelle verfügbar.")
    else:
        print("Discord-Versand übersprungen (kein geplanter oder manueller Lauf).")

    print("\nAuswertung abgeschlossen.")


if __name__ == "__main__":
    main()
