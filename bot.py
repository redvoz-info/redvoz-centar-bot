import html
import os
import re
import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import requests
from bs4 import BeautifulSoup
from google import genai

TG_BOT_TOKEN = os.environ["TG_BOT_TOKEN"]
TG_CHAT_IDS = [chat.strip() for chat in os.environ["TG_CHAT_ID"].split(",") if chat.strip()]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]

API_URL = "https://www.srbvoz.rs/wp-json/wp/v2/info_post?per_page=10"
SITE_URL = "https://w3.srbvoz.rs/redvoznje"
STATE_FILE = "seen_news.json"
SCHEDULE_URL = "https://raw.githubusercontent.com/redvoz-info/rs/main/data/schedule/bg_voz.json"
SCHEDULE_FILE = "schedule.json"
STATION_BG_CENTAR = "Београд Центар"
STATION_VUK = "Вуков споменик"

STATUS_HEADERS = {
    "cancel": "❌ ОТМЕНА:",
    "delay": "⏳ ОПОЗДАНИЕ:",
    "bus": "🚌 ЗАМЕНА:",
    "change": "⚠️ ИЗМЕНЕНИЕ:",
}
ALERT_STATUS_HEADERS = {
    **STATUS_HEADERS,
    "station_closed": "🚫 СТАНЦИЯ ЗАКРЫТА:",
    "station_open": "✅ СТАНЦИЯ ОТКРЫТА:",
}
STATUS_ORDER = ("cancel", "bus", "delay", "change")

KEY_STATION_KEYWORDS = (
    "beograd centar",
    "beograd centr",
    "beogradu centr",
    "београд центар",
    "београд центр",
    "београду центр",
    "prokop",
    "прокоп",
    "vukov spomenik",
    "vukovog spomenik",
    "vukovom spomenik",
    "vukovim spomenik",
    "вуков споменик",
    "вуковог споменик",
    "вуковом споменик",
    "вуковим споменик",
)
SECTION_KEYWORDS = KEY_STATION_KEYWORDS + (
    "karađorđev park",
    "karadjordjev park",
    "карађорђев парк",
    "pančevački most",
    "pancevacki most",
    "панчевачки мост",
)
STATION_INFRA_KEYWORDS = (
    "eskalator",
    "ескалатор",
    "pokretn",
    "покретн",
    "lift",
    "лифт",
    "zatvoren",
    "затворен",
    "zatvaranj",
    "затварањ",
    "otvoren",
    "отворен",
    "otvaranj",
    "отварањ",
    "prijem i otpremu",
    "пријем и отпрему",
    "ulaz i izlaz",
    "улаз и излаз",
    "ulazak i izlazak",
    "улазак и излазак",
    "bez zaustavljanja",
    "без заустављања",
)
BG_VOZ_KEYWORDS = ("bg:voz", "bg voz", "бг:воз", "бг воз")

START_HOUR = 7             # Начало работы: 07:00
END_HOUR = 20              # Конец работы: 20:00
REQUEST_DELAY = 5
MAX_RETRIES = 3
SCHEDULE_RETRIES = 3       # 1 основная + 2 повторные попытки загрузки расписания
GEMINI_MODELS = ("gemini-3.5-flash-lite", "gemini-2.5-flash-lite")  # Основная и резервная модели
GEMINI_RETRY_DELAYS = (10, 15)  # Паузы между повторными попытками при 503/сбое API
TIMEZONE = ZoneInfo("Europe/Belgrade")

client = genai.Client(api_key=GEMINI_API_KEY)


def load_schedule():
    # Загружаем единый справочник БГ:ВОЗ из репозитория redvoz-info/rs с повторами при сетевом сбое
    headers = {"User-Agent": "Mozilla/5.0"}
    raw_data = None
    last_error = None

    for attempt in range(1, SCHEDULE_RETRIES + 1):
        try:
            response = requests.get(SCHEDULE_URL, headers=headers, timeout=30)
            response.raise_for_status()
            data = response.json()
            if isinstance(data, dict) and data:
                raw_data = data
                break
            raise ValueError("Пустой или некорректный JSON расписания")
        except Exception as exc:
            last_error = exc
            print(
                f"Ошибка загрузки расписания (попытка {attempt}/{SCHEDULE_RETRIES}): {exc}"
            )
            if attempt < SCHEDULE_RETRIES:
                time.sleep(REQUEST_DELAY)

    if raw_data is None:
        if os.path.exists(SCHEDULE_FILE):
            print(f"Используем резервный локальный файл {SCHEDULE_FILE}")
            with open(SCHEDULE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        raise RuntimeError(
            f"Не удалось загрузить расписание по {SCHEDULE_URL}: {last_error}"
        ) from last_error

    schedule = {}
    for train_num, train_info in raw_data.items():
        if not isinstance(train_info, dict):
            continue
        stops = train_info.get("stops")
        if not isinstance(stops, list):
            continue

        bg_idx = None
        bg_time = None
        vuk_idx = None
        vuk_time = None

        for idx, stop in enumerate(stops):
            if not isinstance(stop, dict):
                continue
            station = stop.get("station", "").strip()
            if station == STATION_BG_CENTAR and bg_idx is None:
                bg_idx = idx
                bg_time = stop.get("time", "").strip()
            elif station == STATION_VUK and vuk_idx is None:
                vuk_idx = idx
                vuk_time = stop.get("time", "").strip()

        if bg_idx is not None and vuk_idx is not None:
            schedule[str(train_num)] = {
                "route": train_info.get("line", ""),
                "bg_centar": bg_time,
                "vuk": vuk_time,
                "dir": "bg_to_vuk" if bg_idx < vuk_idx else "vuk_to_bg",
            }

    return schedule


def load_seen():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_seen(seen_set):
    recent_ids = sorted(list(seen_set))[-200:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(recent_ids, f, ensure_ascii=False, indent=2)


def clean_html(html_text: str) -> str:
    soup = BeautifulSoup(html_text, "html.parser")
    return soup.get_text(" ", strip=True)


def get_latest_news():
    headers = {"User-Agent": "Mozilla/5.0"}
    posts = []

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = requests.get(API_URL, headers=headers, timeout=30)
            response.raise_for_status()
            data = response.json()

            if isinstance(data, list) and len(data) > 0:
                posts = data
                break
        except Exception as e:
            print(f"Попытка {attempt}: ошибка ({e}), ждём {REQUEST_DELAY} сек...")

        if attempt < MAX_RETRIES:
            time.sleep(REQUEST_DELAY)

    items = []
    for post in posts:
        title = clean_html(post["title"]["rendered"])
        content = clean_html(post["content"]["rendered"])
        link = post.get("link", SITE_URL)
        items.append({
            "id": post["id"],
            "text": f"{title}. {content}",
            "link": link
        })

    return list(reversed(items))


def normalize_route_ru(route: str) -> str:
    # Переводим названия станций из bg_voz.json на русский (кириллица и латиница)
    station_translations = (
        ("Барајево Центар", "Бараево Центр"),
        ("Barajevo Centar", "Бараево Центр"),
        ("Београд Центар", "Белград Центр"),
        ("Beograd Centar", "Белград Центр"),
        ("Лесковац Колубарски", "Лесковац Колубарский"),
        ("Leskovac Kolubarski", "Лесковац Колубарский"),
        ("Панчево Војловица", "Панчево Войловица"),
        ("Pančevo Vojlovica", "Панчево Войловица"),
        ("Pancevo Vojlovica", "Панчево Войловица"),
        ("Панчево Главна", "Панчево Главная"),
        ("Pančevo Glavna", "Панчево Главная"),
        ("Pancevo Glavna", "Панчево Главная"),
        ("Карађорђев парк", "Караджорджев парк"),
        ("Karađorđev park", "Караджорджев парк"),
        ("Karadjordjev park", "Караджорджев парк"),
        ("Панчевачки мост", "Панчевацкий мост"),
        ("Pančevački most", "Панчевацкий мост"),
        ("Pancevacki most", "Панчевацкий мост"),
        ("Вуков споменик", "Вуков споменик"),
        ("Vukov spomenik", "Вуков споменик"),
        ("Нови Београд", "Новый Белград"),
        ("Novi Beograd", "Новый Белград"),
        ("Велики Борак", "Велики Борак"),
        ("Veliki Borak", "Велики Борак"),
        ("Тошин бунар", "Тошин бунар"),
        ("Tošin bunar", "Тошин бунар"),
        ("Tosin bunar", "Тошин бунар"),
        ("Крњача мост", "Крняча мост"),
        ("Krnjača most", "Крняча мост"),
        ("Krnjaca most", "Крняча мост"),
        ("Земун Поље", "Земун Поле"),
        ("Zemun Polje", "Земун Поле"),
        ("Бела Река", "Бела Река"),
        ("Bela Reka", "Бела Река"),
        ("Степојевац", "Степоевац"),
        ("Stepojevac", "Степоевац"),
        ("Младеновац", "Младеновац"),
        ("Mladenovac", "Младеновац"),
        ("Лазаревац", "Лазаревац"),
        ("Lazarevac", "Лазаревац"),
        ("Батајница", "Батайница"),
        ("Batajnica", "Батайница"),
        ("Барајево", "Бараево"),
        ("Barajevo", "Бараево"),
        ("Камендин", "Камендин"),
        ("Kamendin", "Камендин"),
        ("Кнежевац", "Кнежевац"),
        ("Kneževac", "Кнежевац"),
        ("Knezevac", "Кнежевац"),
        ("Раковица", "Раковица"),
        ("Rakovica", "Раковица"),
        ("Ресник", "Ресник"),
        ("Resnik", "Ресник"),
        ("Алтина", "Алтина"),
        ("Altina", "Алтина"),
        ("Вреоци", "Вреоци"),
        ("Vreoci", "Вреоци"),
        ("Кијево", "Киево"),
        ("Kijevo", "Киево"),
        ("Крњача", "Крняча"),
        ("Krnjača", "Крняча"),
        ("Krnjaca", "Крняча"),
        ("Прокоп", "Прокоп"),
        ("Prokop", "Прокоп"),
        ("Земун", "Земун"),
        ("Zemun", "Земун"),
        ("Себеш", "Себеш"),
        ("Sebeš", "Себеш"),
        ("Sebes", "Себеш"),
        ("Овча", "Овча"),
        ("Ovča", "Овча"),
        ("Ovca", "Овча"),
    )

    out = route or ""
    for src, dst in station_translations:
        out = re.sub(
            rf"(?<!\w){re.escape(src)}(?!\w)",
            dst,
            out,
            flags=re.IGNORECASE,
        )

    # Приводим оставшуюся сербскую кириллицу к привычному русскому виду
    replacements = (
        ("Ње", "Не"), ("ње", "не"),
        ("Ња", "Ня"), ("ња", "ня"),
        ("Њу", "Ню"), ("њу", "ню"),
        ("Ље", "Ле"), ("ље", "ле"),
        ("Ља", "Ля"), ("ља", "ля"),
        ("Љу", "Лю"), ("љу", "лю"),
        ("Је", "Е"), ("је", "е"),
        ("Ја", "Я"), ("ја", "я"),
        ("Ју", "Ю"), ("ју", "ю"),
        ("Љ", "Ль"), ("љ", "ль"),
        ("Њ", "Нь"), ("њ", "нь"),
        ("Ђ", "Дж"), ("ђ", "дж"),
        ("Ћ", "Ч"), ("ћ", "ч"),
        ("Џ", "Дж"), ("џ", "дж"),
        ("Ј", "Й"), ("ј", "й"),
    )
    for src, dst in replacements:
        out = out.replace(src, dst)
    return out


RUSSIAN_LANGUAGE_RULE = (
    "ЯЗЫК ОТВЕТА — СТРОГО РУССКИЙ. Запрещено оставлять предложения на сербском, "
    "сербскую латиницу или сербские буквы (ј, ћ, ђ, њ, љ, џ). Переводи на русский "
    "всё: суть, причину и названия станций (Батайница, Овча, Ресник, Земун, "
    "Белград Центр, Вуков споменик). Исключение — только слово SKIP (если новость "
    "не касается участка) и аббревиатура БГ:ВОЗ / BG:VOZ."
)

SERBIAN_SPECIFIC_CHARS_RE = re.compile(r"[јћђњљџčćžšđ]", re.IGNORECASE)
ALLOWED_BRANDS_RE = re.compile(
    r"\b(?:bg\s*:\s*voz|bg\s+voz|бг\s*:\s*воз|бг\s+воз|srbija\s*voz|skip)\b",
    re.IGNORECASE,
)
SERBIAN_WORDS_RE = re.compile(
    r"\b(?:"
    r"voz(?:a|ova|ovi|om|u)?|saobra[cć]aj(?:a|u|em)?|saobra[cć]a(?:ju)?|"
    r"putnik(?:a|e|om)?|putnici|stanic(?:a|e|i|u|om)|"
    r"otkazan(?:a|o|i|e)?|kasn(?:i|e|jenje)|ka[sš]njenj(?:e|a)|"
    r"obave[sš]tava(?:mo)?|polaz(?:i|e|ak|ka)|"
    r"izostaj(?:e|u)|zatvoren(?:a|o|i|e)?|otvoren(?:a|o|i|e)?|"
    r"beograd(?:a|u)?|centar|ne[cć]e|prijem|otprem(?:a|u)|"
    r"воз(?:а|ова|ови|ом|у)?|путник(?:а|е)|путници|станиц(?:а|е|и|у|ом)|"
    r"отказан(?:а|о|и|е)?|касни|касне|"
    r"обавештава(?:мо)?|полаз(?:и|е|ак|ка)|"
    r"затворен(?:а|о|и|е)?|отворен(?:а|о|и|е)?|"
    r"београд(?:а|у)?|центар|отпрем(?:а|у)"
    r")\b",
    re.IGNORECASE,
)
RUSSIAN_LETTER_RE = re.compile(r"[а-яё]", re.IGNORECASE)
NON_RUSSIAN_LETTER_THRESHOLD = 0.15


def looks_serbian(text: str) -> bool:
    if not text or not text.strip():
        return False

    stripped = text.strip()
    if stripped.upper().startswith("SKIP"):
        return False

    cleaned = ALLOWED_BRANDS_RE.sub(" ", stripped)

    if SERBIAN_SPECIFIC_CHARS_RE.search(cleaned):
        return True

    if SERBIAN_WORDS_RE.search(cleaned):
        return True

    alpha_chars = [ch for ch in cleaned if ch.isalpha()]
    if not alpha_chars:
        return False

    non_ru_count = sum(1 for ch in alpha_chars if not RUSSIAN_LETTER_RE.match(ch))
    return (non_ru_count / len(alpha_chars)) > NON_RUSSIAN_LETTER_THRESHOLD


def _strip_dates_and_times(text: str) -> str:
    # Убираем даты, время и годы, чтобы не путать их с номерами поездов
    cleaned = re.sub(r"\b\d{1,2}\.\d{1,2}\.\d{2,4}\.?", " ", text)
    cleaned = re.sub(r"\b\d{1,2}:\d{2}\b", " ", cleaned)
    cleaned = re.sub(r"\b20\d{2}\.?\s*(?:god\w*|г\.?)", " ", cleaned, flags=re.IGNORECASE)
    return cleaned


def extract_matched_trains(serbian_text: str, schedule_data: dict) -> tuple[list[str], bool]:
    # Детерминированно находим номера поездов из schedule_data и проверяем наличие прочих номеров
    cleaned = _strip_dates_and_times(serbian_text)
    all_nums = re.findall(r"\b\d{2,5}\b", cleaned)

    matched = []
    seen_nums = set()
    for num in all_nums:
        if num in schedule_data and num not in seen_nums:
            matched.append(num)
            seen_nums.add(num)

    has_other_train_refs = bool(
        re.search(
            r"(?:voz\w*|br\.|broj\w*|№)\s*\d{2,5}\b|\b[1-9]\d{3,4}\b",
            cleaned,
            flags=re.IGNORECASE,
        )
    )
    return matched, has_other_train_refs


def _call_gemini_json(prompt: str) -> dict:
    last_error = None
    for model_name in GEMINI_MODELS:
        total_attempts = len(GEMINI_RETRY_DELAYS) + 1
        for attempt in range(1, total_attempts + 1):
            try:
                res = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config={"response_mime_type": "application/json"},
                )
                raw_text = (res.text or "").strip()
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict):
                    return parsed
                raise ValueError(f"Некорректный JSON-ответ модели {model_name}: {parsed}")
            except Exception as exc:
                last_error = exc
                print(
                    f"Gemini ошибка ({model_name}, попытка {attempt}/{total_attempts}): {exc}"
                )
                if attempt <= len(GEMINI_RETRY_DELAYS):
                    delay = GEMINI_RETRY_DELAYS[attempt - 1]
                    print(f"Ждём {delay} сек перед повтором...")
                    time.sleep(delay)
        if model_name != GEMINI_MODELS[-1]:
            print(f"Переключение с модели {model_name} на резервную...")

    raise last_error


def _call_gemini_text(prompt: str) -> str:
    last_error = None
    for model_name in GEMINI_MODELS:
        total_attempts = len(GEMINI_RETRY_DELAYS) + 1
        for attempt in range(1, total_attempts + 1):
            try:
                res = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )
                raw_text = (res.text or "").strip()
                if raw_text:
                    return raw_text
                raise ValueError(f"Пустой текстовый ответ модели {model_name}")
            except Exception as exc:
                last_error = exc
                print(
                    f"Gemini ошибка перевода ({model_name}, попытка {attempt}/{total_attempts}): {exc}"
                )
                if attempt <= len(GEMINI_RETRY_DELAYS):
                    delay = GEMINI_RETRY_DELAYS[attempt - 1]
                    print(f"Ждём {delay} сек перед повтором...")
                    time.sleep(delay)
        if model_name != GEMINI_MODELS[-1]:
            print(f"Переключение с модели {model_name} на резервную...")

    raise last_error


def _translate_to_russian(text: str) -> str:
    prompt = (
        "Переведи этот текст строго на русский язык, сохранив формат, эмодзи, "
        f"номера поездов и время:\n{text}"
    )
    return _call_gemini_text(prompt)


def _classify_matched_trains(serbian_text: str, matched_trains: list[str]) -> dict[str, str]:
    trains_list = ", ".join(matched_trains)
    prompt = f"""Classify how this Srbijavoz news affects these specific trains on the rail section [Beograd centar — Vukov spomenik]: {trains_list}.

Line station order:
Batajnica – Zemun – Novi Beograd – [Beograd centar – Karađorđev park – Vukov spomenik] – Pančevački most – Krnjača – Ovča

RULES:
- Determine status from the ACTUAL BODY CONTENT, NOT the headline! Srbijavoz titles almost always say "Izmena saobraćaja" even when trains are cancelled ("neće saobraćati", "otkazani", "izostaju").
- For EACH train in [{trains_list}], assign one value:
  - "cancel": train is fully cancelled ("neće saobraćati", "otkazan", "izostaje") OR partially cancelled on a segment that includes/breaks [Beograd centar — Vukov spomenik] (e.g., cancelled on Beograd centar – Ovča, Batajnica – Vukov spomenik, or Zemun – Pančevački most).
  - "delay": train is delayed ("kasni", "kašnjenje").
  - "bus": replaced by bus ("autobus") on [Beograd centar — Vukov spomenik].
  - "change": other traffic change affecting [Beograd centar — Vukov spomenik] (not cancel/delay/bus).
  - "skip": ONLY if the news explicitly states a partial cancellation/change strictly OUTSIDE [Beograd centar — Vukov spomenik] (e.g., only on Pančevački most – Ovča, Krnjača – Ovča, or Batajnica – Zemun) so the train still runs normally between Beograd centar and Vukov spomenik.

Return JSON ONLY:
{{"trains": {{"<train_number>": "cancel|delay|bus|change|skip"}}}}

News:
{serbian_text}"""

    parsed = _call_gemini_json(prompt)
    raw_map = parsed.get("trains")
    if not isinstance(raw_map, dict):
        raw_map = {}

    valid_statuses = set(STATUS_HEADERS.keys()) | {"skip"}
    normalized: dict[str, str] = {}
    for num in matched_trains:
        val = str(raw_map.get(num, "")).strip().lower()
        if val in valid_statuses:
            normalized[num] = val

    # Защита: если модель пропустила ключ для одного из найденных поездов, наследуем статус других
    fallback_status = next(
        (st for st in normalized.values() if st in STATUS_HEADERS),
        "change",
    )
    for num in matched_trains:
        if num not in normalized:
            normalized[num] = fallback_status

    return normalized


def _classify_section_alert(serbian_text: str) -> dict:
    prompt = f"""{RUSSIAN_LANGUAGE_RULE}

Check if this Srbijavoz news reports:
1) closure, reopening, or infrastructure failure/malfunction (e.g., escalators / pokretne stepenice, elevators / liftovi, entrances/exits, platforms, power outage) at stations "Vukov spomenik" (Вуков споменик) or "Beograd Centar" / "Prokop" (Београд Центар / Прокоп) — EVEN IF there are no train numbers and even if trains still pass through without stopping or run normally; OR
2) a track/station disruption, repair, power outage, or system-wide BG:VOZ alert that directly affects train movement on the section [Beograd centar — Vukov spomenik].

RULES:
- ALWAYS return affects_section=true if the news reports closure for passenger boarding/alighting, reopening, or infrastructure malfunction/failure (such as broken escalators or elevators) at Vukov spomenik or Beograd Centar (Prokop), even without train numbers.
- Also return affects_section=true if train traffic on [Beograd centar — Vukov spomenik] itself is suspended, disrupted, repaired, bus-replaced, or restored (including system-wide BG:VOZ alerts without train numbers).
- Return affects_section=false ONLY if the news is strictly about specific trains NOT on the Beograd centar — Vukov spomenik BG:VOZ route (e.g., InterCity/Regio trains to Niš, Novi Sad, Subotica, Valjevo, Bar departing from Beograd centar), ticket offices ("blagajne"), promotions, or unrelated routes/stations.
- Determine status from ACTUAL BODY CONTENT, NOT the headline:
  - "station_closed": Vukov spomenik or Beograd Centar (Prokop) is closed for passenger boarding/alighting (e.g., "zatvorena za prijem i otpremu putnika", trains pass without stopping).
  - "station_open": Vukov spomenik or Beograd Centar (Prokop) is open/working again (e.g., "ponovo otvorena", "ponovo u funkciji", boarding/alighting resumed).
  - "cancel": train traffic on the section is suspended/cancelled.
  - "delay": train delays on the section.
  - "bus": replaced by bus on the section.
  - "change": infrastructure failure/malfunction (e.g., broken escalators/elevators) at Vukov spomenik or Beograd Centar (Prokop) when the station is NOT closed, or other traffic changes on the section.
- If affects_section=true, provide "note": 1 ultra-short phrase STRICTLY IN RUSSIAN (max 12 words, plain text, no HTML/Markdown, do not repeat the status prefix, do not retell the full news).

Return JSON ONLY (JSON keys and "status" remain as specified; "note" MUST be strictly in Russian):
{{"affects_section": true, "status": "station_closed|station_open|cancel|delay|bus|change", "note": "..."}}

Примеры правильных ответов на русском:
- Отмена движения:
  {{"affects_section": true, "status": "cancel", "note": "Движение БГ:ВОЗ на участке Белград Центр — Вуков споменик приостановлено"}}
- Закрытие станции:
  {{"affects_section": true, "status": "station_closed", "note": "Станция Вуков споменик закрыта на вход и выход из-за поломки эскалаторов"}}
- Новость не касается участка:
  {{"affects_section": false, "status": "change", "note": "SKIP"}}

News:
{serbian_text}

{RUSSIAN_LANGUAGE_RULE}"""

    return _call_gemini_json(prompt)


def _normalize_alert_status(raw_status: str) -> str:
    status = str(raw_status or "change").strip().lower().replace("-", "_")
    if status in ("station_reopened", "station_opened"):
        return "station_open"
    if status == "station_close":
        return "station_closed"
    return status


def _format_section_alert(alert: dict) -> str:
    if not alert.get("affects_section"):
        return "SKIP"

    status = _normalize_alert_status(alert.get("status", "change"))
    header = ALERT_STATUS_HEADERS.get(status, ALERT_STATUS_HEADERS["change"])
    note = str(alert.get("note", "")).strip()
    return f"{header}\n{note}" if note else header


def format_trains_message(
    matched_trains: list[str],
    train_statuses: dict[str, str],
    schedule_data: dict,
) -> str:
    # Собираем итоговый текст строго по данным schedule_data с группировкой по статусу
    grouped: dict[str, list[str]] = {st: [] for st in STATUS_ORDER}
    for num in matched_trains:
        status = train_statuses.get(num, "skip")
        if status not in grouped:
            continue
        info = schedule_data[num]
        route = normalize_route_ru(info.get("route", ""))
        bg_time = info.get("bg_centar", "")
        vuk_time = info.get("vuk", "")
        if info.get("dir") == "bg_to_vuk":
            times_part = f"Белград Центр: {bg_time} → Вуков споменик: {vuk_time}"
        else:
            times_part = f"Вуков споменик: {vuk_time} → Белград Центр: {bg_time}"
        grouped[status].append(f"- № {num} ({route}) | {times_part}")

    blocks = []
    for status in STATUS_ORDER:
        lines = grouped[status]
        if lines:
            blocks.append(STATUS_HEADERS[status] + "\n" + "\n".join(lines))

    if not blocks:
        return "SKIP"
    return "\n\n".join(blocks)


def _ensure_russian_result(result: str) -> str:
    if not result or result.strip().upper().startswith("SKIP"):
        return result

    if not looks_serbian(result):
        return result

    print(f"Обнаружен сербский текст в ответе, запускаем повторный перевод: {result}")
    translated = _translate_to_russian(result)
    if not translated or looks_serbian(translated):
        raise RuntimeError(
            f"Текст остался на сербском после повторного перевода: {translated!r}"
        )
    return translated


def filter_and_format(serbian_text: str, schedule_data: dict) -> str:
    matched_trains, has_other_train_refs = extract_matched_trains(serbian_text, schedule_data)
    normalized_text = re.sub(r"[\s\-–—]+", " ", serbian_text.lower())
    mentions_key_station = any(kw in normalized_text for kw in KEY_STATION_KEYWORDS)
    mentions_section = mentions_key_station or any(
        kw in normalized_text for kw in SECTION_KEYWORDS
    )
    mentions_bg_voz = any(kw in normalized_text for kw in BG_VOZ_KEYWORDS)
    mentions_station_infra = any(kw in normalized_text for kw in STATION_INFRA_KEYWORDS)

    if matched_trains:
        train_statuses = _classify_matched_trains(serbian_text, matched_trains)
        print(f"Совпавшие поезда: {matched_trains} | статусы: {train_statuses}")
        trains_message = format_trains_message(matched_trains, train_statuses, schedule_data)

        # Если новость с номерами поездов также касается закрытия, открытия или инфраструктуры ключевой станции
        if mentions_key_station and mentions_station_infra:
            alert = _classify_section_alert(serbian_text)
            print(f"Проверка статуса станции (в новости с поездами): {alert}")
            alert_message = _format_section_alert(alert)
            if alert_message != "SKIP":
                alert_status = _normalize_alert_status(alert.get("status", ""))
                if alert_status in ("station_closed", "station_open"):
                    if trains_message != "SKIP":
                        return _ensure_russian_result(f"{alert_message}\n\n{trains_message}")
                    return _ensure_russian_result(alert_message)
                if trains_message == "SKIP":
                    return _ensure_russian_result(alert_message)

        return _ensure_russian_result(trains_message)

    # Без совпавших поездов вызываем Gemini при упоминании станций участка или общем сбое BG:VOZ без номеров
    if not mentions_section and not (mentions_bg_voz and not has_other_train_refs):
        print("Локальный пропуск (нет поездов из расписания и упоминаний участка)")
        return "SKIP"

    alert = _classify_section_alert(serbian_text)
    print(f"Проверка общей новости по участку: {alert}")
    return _ensure_russian_result(_format_section_alert(alert))


def send_to_telegram(text: str) -> bool:
    if not TG_CHAT_IDS:
        print("Telegram: список TG_CHAT_ID пуст, отправка не выполнена.")
        return False
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    any_sent = False
    for chat_id in TG_CHAT_IDS:
        try:
            data = {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True
            }
            resp = requests.post(url, json=data, timeout=15)
            resp.raise_for_status()
            any_sent = True
            print(f"Отправлено в {chat_id}")
        except Exception as e:
            print(f"Ошибка отправки в {chat_id}: {e}")
    return any_sent


def main():
    now = datetime.now(TIMEZONE)
    print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] Проверка для участка Beograd centar — Vukov spomenik...")

    if not (START_HOUR <= now.hour < END_HOUR):
        print("Ночной режим. Выход.")
        return

    schedule_data = load_schedule()
    seen = load_seen()
    news_list = get_latest_news()
    new_items = [item for item in news_list if item["id"] not in seen]

    for item in new_items:
        try:
            result = filter_and_format(item["text"], schedule_data)
        except Exception as exc:
            # Не добавляем ID в seen_news.json, чтобы новость обработалась при следующем запуске
            print(f"Пропуск новости ID {item['id']} из-за сбоя Gemini API: {exc}")
            continue

        if result.upper().startswith("SKIP"):
            print(f"Пропущено (ID {item['id']} — не касается участка Прокоп-Вук)")
            seen.add(item["id"])
            save_seen(seen)
        else:
            safe_result = html.escape(result)
            safe_link = html.escape(str(item["link"]), quote=True)
            message = (
                f"🚆 <b>БГ:ВОЗ (Центр ↔ Вук)</b>\n"
                f"{safe_result}\n\n"
                f"<a href='{safe_link}'>Подробнее</a> | <a href='{SITE_URL}'>Расписание</a>"
            )
            if send_to_telegram(message):
                print(f"Отправлено (ID {item['id']}): {result}")
                seen.add(item["id"])
                save_seen(seen)
            else:
                print(
                    f"Новость ID {item['id']} не отмечена как обработанная из-за сбоя отправки в Telegram"
                )
        time.sleep(2)


if __name__ == "__main__":
    main()
