import datetime
import hashlib
import html
import json
import os
import re
import shutil
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlparse

import yaml
from yaml.loader import SafeLoader
from jinja2 import Environment, FileSystemLoader

try:
    from PIL import Image, ImageOps
except ImportError:
    raise SystemExit(
        "ОШИБКА: не установлена библиотека Pillow (нужна для обработки картинок дипломов). "
        "Выполните: pip3 install --user -r requirements.txt"
    )

RU_MONTHS = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]

VIDEOS_PATH = "data/videos.json"
THUMB_DIR = os.path.join("public", "resources", "video-thumbs")
THUMB_URL_PREFIX = "/resources/video-thumbs"
MAXRES_MIN_BYTES = 10000  # a missing maxresdefault.jpg still returns HTTP 200 with a tiny grey placeholder

EDUCATION_PATH = "data/education.yaml"
DOCS_SRC_DIR = "assets/documents"
DOCS_FULL_DIR = os.path.join("public", "resources", "education")
DOCS_FULL_URL_PREFIX = "/resources/education"
DOCS_THUMB_DIR = os.path.join("public", "resources", "education", "thumbs")
DOCS_THUMB_URL_PREFIX = "/resources/education/thumbs"
DOCS_FULL_MAX_SIDE = 1600  # не увеличиваем, только ограничиваем сверху
DOCS_THUMB_MAX_SIDE = 500
DOCS_JPEG_QUALITY = 82

MATERIALS_PATH = "data/materials.yaml"
MATERIALS_SRC_DIR = "assets/materials"
MATERIALS_DIR = os.path.join("public", "materials")
MATERIALS_URL_PREFIX = "/materials"
# Свёрнутые «Материалы» на главной: избранные листы (favorite: true), но не
# больше MATERIALS_FAVORITES_MAX; без избранных — первые MATERIALS_COLLAPSED_DEFAULT.
MATERIALS_COLLAPSED_DEFAULT = 3
MATERIALS_FAVORITES_MAX = 4

TOPICS_DIR = "data/topics"
TOPIC_TEMPLATE = "topic.html.template"
PRACTICES_TEMPLATE = "practices.html.template"

VIDEO_ARTICLES_DIR = "data/video"
STATI_DIR = "data/stati"
ARTICLE_TEMPLATE = "article.html.template"
STATI_HUB_PATH = "data/stati-hub.yaml"
STATI_TEMPLATE = "stati.html.template"

# Ссылки на тематические страницы в общем подвале (partials/icons.html ->
# site_footer), в этом порядке. Страница, которой нет в data/topics/, в подвал
# не попадает.
FOOTER_TOPICS = [
    ("Планирование беременности", "planirovanie-beremennosti"),
    ("Бесплодие и диагнозы", "besplodie-i-diagnozy"),
    ("ЭКО", "eko"),
    ("Беременность", "beremennost"),
    ("Потеря беременности", "poterya-beremennosti"),
    ("Менопауза", "menopauza"),
    ("Вдали от дома", "vdali-ot-doma"),
]

YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com",
    "youtube-nocookie.com", "www.youtube-nocookie.com",
}
YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

# Однобуквенные и короткие предлоги/союзы, после которых ставится неразрывный пробел.
# "со", "обо" и другие составные формы сознательно не считаются за "с"/"о" — совпадение
# по целому слову (\b...\b) само это обеспечивает.
NBSP_WORDS = ["в", "с", "к", "о", "у", "и", "а", "на", "по", "за", "из", "от", "до", "не"]
NBSP_RE = re.compile(r"\b(" + "|".join(NBSP_WORDS) + r")\b[ \t]+", re.IGNORECASE)

# Инициалы вида "И.В." или "А." — неразрывный пробел перед фамилией. Отрицательный
# lookbehind не даёт зацепить хвост обычного слова/аббревиатуры (например "США.").
INITIALS_RE = re.compile(r"(?<![А-Яа-яЁё])((?:[А-ЯЁ]\.){1,3})[ \t]+")

# Число и сокращение "ч" (часы) — неразрывный пробел между ними, например "144 ч".
HOURS_RE = re.compile(r"(?<=\d)[ \t]+(?=ч\b)")

# Первый год из поля "year" таймлайна (например "2021" из "2021–2023") — по нему
# таймлайн сортируется автоматически, независимо от порядка записей в файле.
TIMELINE_YEAR_RE = re.compile(r"\d{4}")

# Дефис между буквами ("по-разному", "интервью-знакомство") — неразрывный дефис
# (U+2011), чтобы слово с дефисом не разрывалось переносом строки. Общее правило
# для всего текста тематических страниц (data/topics/*.yaml), а не точечная правка.
NOBREAK_HYPHEN_RE = re.compile(r"(?<=[A-Za-zА-Яа-яЁё])-(?=[A-Za-zА-Яа-яЁё])")

# Ссылка внутри текста тематической страницы: [текст](адрес). Адрес не проходит
# через расстановку неразрывных пробелов/дефисов, внешние ссылки (http…)
# открываются в новой вкладке, внутренние (/#…, #…) — в той же.
TOPIC_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")


def ru_date(d):
    return f"{d.day} {RU_MONTHS[d.month - 1]} {d.year}"


def apply_nbsp(text):
    """Расставляет неразрывные пробелы в обычном тексте без ручной разметки:
    после инициалов, между числом и "ч", после коротких предлогов/союзов."""
    if not text:
        return text
    text = INITIALS_RE.sub(lambda m: m.group(1) + " ", text)
    text = HOURS_RE.sub(" ", text)
    text = NBSP_RE.sub(lambda m: m.group(1) + " ", text)
    return text


# Выделение в плашках первого экрана (settings.yaml -> hero_stats): **текст**.
HERO_STAT_STRONG_RE = re.compile(r"\*\*(.+?)\*\*")


def hero_stat_html(text, stats):
    """Плашка первого экрана: подставляет цифры из stats ({sessions} и т. п.),
    расставляет неразрывные пробелы и превращает **текст** в <strong>."""
    text = apply_nbsp(text.format(**stats))
    return HERO_STAT_STRONG_RE.sub(r"<strong>\1</strong>", text)


def _topic_typography(text):
    text = apply_nbsp(text)
    if not text:
        return text
    return NOBREAK_HYPHEN_RE.sub("‑", text)


def apply_topic_nbsp(text):
    """Как apply_nbsp(), но дополнительно для текста тематических страниц —
    делает дефис внутри слова неразрывным (см. NOBREAK_HYPHEN_RE) и превращает
    [текст](адрес) в ссылку (см. TOPIC_LINK_RE)."""
    if not text:
        return text
    parts = []
    pos = 0
    for m in TOPIC_LINK_RE.finditer(text):
        parts.append(_topic_typography(text[pos:m.start()]))
        url = m.group(2)
        external = ' target="_blank" rel="noopener"' if url.startswith(("http://", "https://")) else ""
        parts.append(f'<a href="{html.escape(url)}"{external}>{_topic_typography(m.group(1))}</a>')
        pos = m.end()
    parts.append(_topic_typography(text[pos:]))
    return "".join(parts)


def extract_youtube_id(raw_url):
    url = (raw_url or "").strip()
    if not url:
        return None
    if "//" not in url:
        url = "https://" + url
    try:
        parsed = urlparse(url)
    except ValueError:
        return None

    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    candidate = None

    if host in ("youtu.be", "www.youtu.be"):
        trimmed = path.strip("/")
        candidate = trimmed.split("/")[0] if trimmed else None
    elif host in YOUTUBE_HOSTS:
        parts = [p for p in path.split("/") if p]
        if parts and parts[0] in ("shorts", "embed", "live") and len(parts) > 1:
            candidate = parts[1]
        elif path in ("/watch", "/watch/"):
            values = parse_qs(parsed.query).get("v")
            candidate = values[0] if values else None

    if candidate and YOUTUBE_ID_RE.match(candidate):
        return candidate
    return None


def is_shorts_url(raw_url):
    return "/shorts/" in (raw_url or "")


def fetch_thumbnail(video_id):
    """Скачивает обложку видео во время сборки. Возвращает URL на сайте или None,
    если скачать не удалось (в этом случае сборка не останавливается)."""
    os.makedirs(THUMB_DIR, exist_ok=True)
    dest = os.path.join(THUMB_DIR, f"{video_id}.jpg")
    headers = {"User-Agent": "Mozilla/5.0 (compatible; site-build-thumbnail-fetch/1.0)"}

    for name in ("maxresdefault", "hqdefault"):
        url = f"https://i.ytimg.com/vi/{video_id}/{name}.jpg"
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = resp.read()
        except (urllib.error.URLError, TimeoutError, OSError):
            continue

        if len(data) < 500:
            continue
        if name == "maxresdefault" and len(data) < MAXRES_MIN_BYTES:
            # maxresdefault.jpg не существует для этого видео — YouTube всё равно
            # отвечает 200 с маленькой серой заглушкой, её отбрасываем.
            continue

        with open(dest, "wb") as f:
            f.write(data)
        return f"{THUMB_URL_PREFIX}/{video_id}.jpg"

    return None


_thumb_cache = {}


def video_thumb(video_id):
    """Обложка для превью видео на тематических страницах, подборках и в
    статьях — та же, что в разделе «Видео» на главной (скачивается при
    сборке, один раз на видео). None — обложку скачать не удалось."""
    if video_id not in _thumb_cache:
        _thumb_cache[video_id] = fetch_thumbnail(video_id)
    return _thumb_cache[video_id]


def load_videos():
    try:
        with open(VIDEOS_PATH, "r", encoding="utf-8") as f:
            raw_text = f.read()
    except FileNotFoundError:
        raise SystemExit(f"ОШИБКА в {VIDEOS_PATH}: файл не найден.")

    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as e:
        raise SystemExit(
            f"ОШИБКА в {VIDEOS_PATH}: файл повреждён (некорректный JSON) — "
            f"строка {e.lineno}, столбец {e.colno}: {e.msg}. "
            f"Скорее всего, рядом с этим местом пропущена или лишняя запятая либо кавычка."
        )

    if not isinstance(raw, list) or not raw:
        raise SystemExit(
            f"ОШИБКА в {VIDEOS_PATH}: файл должен содержать список видео в квадратных скобках [ ... ], "
            f"и в нём должно быть хотя бы одно видео."
        )

    videos = []
    seen_ids = {}
    featured_ids = []
    for i, item in enumerate(raw, start=1):
        label = f"видео №{i}"
        if not isinstance(item, dict):
            raise SystemExit(f"ОШИБКА в {VIDEOS_PATH}: {label} должно быть объектом в фигурных скобках {{ ... }}.")

        url = item.get("url")
        title = item.get("title")
        note = item.get("note", "")
        featured = bool(item.get("featured", False))

        if not isinstance(url, str) or not url.strip():
            raise SystemExit(f"ОШИБКА в {VIDEOS_PATH}: у {label} не указана ссылка (\"url\").")
        if not isinstance(title, str) or not title.strip():
            raise SystemExit(
                f"ОШИБКА в {VIDEOS_PATH}: у {label} (ссылка: {url}) не указано название (\"title\")."
            )

        video_id = extract_youtube_id(url)
        if not video_id:
            raise SystemExit(
                f"ОШИБКА в {VIDEOS_PATH}: у {label} «{title}» не получилось распознать ссылку на YouTube "
                f"({url}). Проверьте, что это правильная ссылка на видео или Shorts, скопированная из YouTube."
            )
        if video_id in seen_ids:
            raise SystemExit(
                f"ОШИБКА в {VIDEOS_PATH}: одно и то же видео указано дважды — {label} и {seen_ids[video_id]}."
            )
        seen_ids[video_id] = label

        # main.js экранирует текст видео, поэтому &nbsp; (например, перед тире
        # в описании, скопированном из data/topics/) заменяем на сам символ.
        thumb_url = video_thumb(video_id)
        videos.append({
            "id": video_id,
            "title": apply_nbsp(title.strip().replace("&nbsp;", "\u00a0")),
            "note": apply_nbsp(note.strip().replace("&nbsp;", "\u00a0")) if isinstance(note, str) else "",
            "isShorts": is_shorts_url(url),
            "thumb": thumb_url or f"{THUMB_URL_PREFIX}/{video_id}.jpg",
            "thumbOk": thumb_url is not None,
            "order": i - 1,
        })

        if featured:
            featured_ids.append(video_id)

    initial_main_id = featured_ids[0] if featured_ids else videos[0]["id"]

    videos_json = json.dumps(
        {"initialMainId": initial_main_id, "videos": videos},
        ensure_ascii=False,
    ).replace("</", "<\\/")

    return videos_json


def process_document_image(file_name, src_path):
    """Готовит из одной загруженной картинки документа две копии для сайта:
    полноразмерную (для увеличения по клику) и маленькую (для плитки на
    странице «Образование»). Возвращает (url_full, url_thumb). Если картинку
    не получилось прочитать — останавливает сборку понятной ошибкой."""
    try:
        with Image.open(src_path) as img:
            # exif_transpose разворачивает фото по EXIF-ориентации (например,
            # повёрнутый бок к верху скан) — это нужно сделать ДО того, как
            # EXIF будет выброшен.
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")

            # Удаляем метаданные (EXIF/GPS — геолокация, модель телефона и т.п.):
            # явно вычищаем info и не передаём exif= при сохранении, чтобы
            # приватные данные не попали на сайт ни при каких условиях.
            img.info.pop("exif", None)

            os.makedirs(DOCS_FULL_DIR, exist_ok=True)
            os.makedirs(DOCS_THUMB_DIR, exist_ok=True)

            full = img.copy()
            full.info.pop("exif", None)
            full.thumbnail((DOCS_FULL_MAX_SIDE, DOCS_FULL_MAX_SIDE), Image.LANCZOS)
            full.save(os.path.join(DOCS_FULL_DIR, file_name), "JPEG", quality=DOCS_JPEG_QUALITY)

            thumb = img.copy()
            thumb.info.pop("exif", None)
            thumb.thumbnail((DOCS_THUMB_MAX_SIDE, DOCS_THUMB_MAX_SIDE), Image.LANCZOS)
            thumb.save(os.path.join(DOCS_THUMB_DIR, file_name), "JPEG", quality=DOCS_JPEG_QUALITY)
    except SystemExit:
        raise
    except Exception as e:
        raise SystemExit(
            f"ОШИБКА: не получилось обработать картинку {src_path}: {e}. "
            f"Проверьте, что это нормальный файл JPG и он не повреждён."
        )

    return f"{DOCS_FULL_URL_PREFIX}/{file_name}", f"{DOCS_THUMB_URL_PREFIX}/{file_name}"


def _compose_timeline_meta(kind, author, hours):
    return " · ".join(part for part in (kind, author, hours) if part)


def load_education():
    try:
        with open(EDUCATION_PATH, "r", encoding="utf-8") as f:
            raw = yaml.load(f, Loader=SafeLoader)
    except FileNotFoundError:
        raise SystemExit(f"ОШИБКА в {EDUCATION_PATH}: файл не найден.")
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" (примерно строка {mark.line + 1})" if mark else ""
        raise SystemExit(
            f"ОШИБКА в {EDUCATION_PATH}: файл повреждён{where} — {e}. "
            f"Скорее всего, рядом пропущен отступ, двоеточие или кавычка."
        )

    if not isinstance(raw, dict):
        raise SystemExit(
            f"ОШИБКА в {EDUCATION_PATH}: файл должен содержать три раздела — "
            f"timeline, memberships, documents."
        )

    display_cfg = raw.get("display") or {}
    if not isinstance(display_cfg, dict):
        raise SystemExit(f"ОШИБКА в {EDUCATION_PATH}: раздел \"display\" должен быть блоком с числами.")

    def _visible_count(key, default):
        value = display_cfg.get(key, default)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise SystemExit(
                f"ОШИБКА в {EDUCATION_PATH}: display.{key} должно быть целым числом не меньше 1."
            )
        return value

    timeline_visible = _visible_count("timeline_visible", 5)
    documents_visible = _visible_count("documents_visible", 4)

    timeline = []
    for i, item in enumerate(raw.get("timeline") or [], start=1):
        label = f"запись №{i} таймлайна (timeline)"
        if not isinstance(item, dict):
            raise SystemExit(f"ОШИБКА в {EDUCATION_PATH}: {label} должна быть блоком с полями (year, title, ...).")
        year = item.get("year")
        title = item.get("title")
        if not isinstance(year, str) or not year.strip():
            raise SystemExit(f"ОШИБКА в {EDUCATION_PATH}: у {label} не указан \"year\".")
        if not isinstance(title, str) or not title.strip():
            raise SystemExit(f"ОШИБКА в {EDUCATION_PATH}: у {label} ({year}) не указан \"title\".")
        if not bool(item.get("show", True)):
            continue
        year = year.strip()
        year_match = TIMELINE_YEAR_RE.search(year)
        if not year_match:
            raise SystemExit(
                f"ОШИБКА в {EDUCATION_PATH}: у {label} поле \"year\" ({year!r}) должно содержать "
                f"год из 4 цифр (например \"2022\" или \"2021–2023\") — по нему сайт сортирует таймлайн."
            )
        hours = (item.get("hours") or "").strip()
        author = (item.get("author") or "").strip()
        kind = (item.get("kind") or "").strip()
        note = (item.get("note") or "").strip()
        featured = item.get("featured", False)
        if not isinstance(featured, bool):
            raise SystemExit(
                f"ОШИБКА в {EDUCATION_PATH}: у {label} ({year}) поле \"featured\" должно быть "
                f"true или false (без кавычек)."
            )
        timeline.append({
            "_sort_year": int(year_match.group()),
            "year": apply_nbsp(year),
            "title": apply_nbsp(title.strip()),
            "meta": apply_nbsp(_compose_timeline_meta(kind, author, hours)),
            "note": apply_nbsp(note),
            "featured": featured,
        })

    # Таймлайн всегда сортируется по году (по возрастанию), независимо от порядка
    # записей в файле — так записи можно дописывать куда угодно, не задумываясь
    # о сортировке руками. sort() в Python устойчив (stable), поэтому записи
    # с одинаковым годом остаются в том порядке, в котором их добавили в файл.
    timeline.sort(key=lambda t: t["_sort_year"])
    # Свёрнутый вид: если хотя бы одна запись помечена featured: true, сразу
    # видны только такие записи; иначе — первые timeline_visible по году.
    # Остальные помечаются "extra" и прячутся через CSS, но остаются в HTML.
    timeline_has_featured = any(t["featured"] for t in timeline)
    for i, t in enumerate(timeline, start=1):
        del t["_sort_year"]
        t["extra"] = not t["featured"] if timeline_has_featured else i > timeline_visible

    memberships = []
    for i, item in enumerate(raw.get("memberships") or [], start=1):
        label = f"запись №{i} в memberships"
        if not isinstance(item, dict):
            raise SystemExit(f"ОШИБКА в {EDUCATION_PATH}: {label} должна быть блоком с полями (text, show).")
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise SystemExit(f"ОШИБКА в {EDUCATION_PATH}: у {label} не указан \"text\".")
        if not bool(item.get("show", True)):
            continue
        memberships.append({"text": apply_nbsp(text.strip())})

    documents = []
    seen_files = {}
    for i, item in enumerate(raw.get("documents") or [], start=1):
        label = f"документ №{i}"
        if not isinstance(item, dict):
            raise SystemExit(f"ОШИБКА в {EDUCATION_PATH}: {label} должен быть блоком с полями (file, caption, show).")
        file_name = item.get("file")
        caption = item.get("caption")
        if not isinstance(file_name, str) or not file_name.strip():
            raise SystemExit(f"ОШИБКА в {EDUCATION_PATH}: у {label} не указан \"file\".")
        if not isinstance(caption, str) or not caption.strip():
            raise SystemExit(f"ОШИБКА в {EDUCATION_PATH}: у {label} ({file_name}) не указана \"caption\".")
        file_name = file_name.strip()
        if file_name in seen_files:
            raise SystemExit(
                f"ОШИБКА в {EDUCATION_PATH}: файл «{file_name}» указан дважды — {label} и {seen_files[file_name]}."
            )
        seen_files[file_name] = label

        if not bool(item.get("show", True)):
            continue

        src_path = os.path.join(DOCS_SRC_DIR, file_name)
        if not os.path.isfile(src_path):
            raise SystemExit(
                f"ОШИБКА в {EDUCATION_PATH}: у {label} указан файл «{file_name}», "
                f"но его нет в папке {DOCS_SRC_DIR}/. Проверьте имя файла (регистр букв важен)."
            )

        url_full, url_thumb = process_document_image(file_name, src_path)
        documents.append({
            "url_full": url_full,
            "url_thumb": url_thumb,
            "caption": apply_nbsp(caption.strip()),
        })

    return {
        "timeline": timeline,
        "memberships": memberships,
        "documents": documents,
        "timeline_has_featured": timeline_has_featured,
        "documents_visible": documents_visible,
    }


def load_materials():
    try:
        with open(MATERIALS_PATH, "r", encoding="utf-8") as f:
            raw = yaml.load(f, Loader=SafeLoader)
    except FileNotFoundError:
        raise SystemExit(f"ОШИБКА в {MATERIALS_PATH}: файл не найден.")
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" (примерно строка {mark.line + 1})" if mark else ""
        raise SystemExit(
            f"ОШИБКА в {MATERIALS_PATH}: файл повреждён{where} — {e}. "
            f"Скорее всего, рядом пропущен отступ, двоеточие или кавычка."
        )

    if not isinstance(raw, dict):
        raise SystemExit(f"ОШИБКА в {MATERIALS_PATH}: файл должен содержать раздел materials.")

    labels_order = raw.get("labels") or []
    if not isinstance(labels_order, list) or not all(isinstance(l, str) and l.strip() for l in labels_order):
        raise SystemExit(
            f"ОШИБКА в {MATERIALS_PATH}: раздел \"labels\" в начале файла должен быть списком названий меток."
        )
    labels_order = [l.strip() for l in labels_order]
    valid_labels = set(labels_order)

    materials = []
    seen_files = {}
    seen_card_ids = {}
    for i, item in enumerate(raw.get("materials") or [], start=1):
        label = f"материал №{i}"
        if not isinstance(item, dict):
            raise SystemExit(
                f"ОШИБКА в {MATERIALS_PATH}: {label} должен быть блоком с полями "
                f"(title, description, pages, file, video_url, show)."
            )
        title = item.get("title")
        description = item.get("description")
        pages = item.get("pages")
        file_name = item.get("file")
        if not isinstance(title, str) or not title.strip():
            raise SystemExit(f"ОШИБКА в {MATERIALS_PATH}: у {label} не указан \"title\".")
        if not isinstance(description, str) or not description.strip():
            raise SystemExit(f"ОШИБКА в {MATERIALS_PATH}: у {label} ({title}) не указан \"description\".")
        if not isinstance(pages, int) or isinstance(pages, bool) or pages < 1:
            raise SystemExit(
                f"ОШИБКА в {MATERIALS_PATH}: у {label} ({title}) поле \"pages\" должно быть "
                f"целым числом не меньше 1 (без кавычек)."
            )
        if not isinstance(file_name, str) or not file_name.strip():
            raise SystemExit(f"ОШИБКА в {MATERIALS_PATH}: у {label} ({title}) не указан \"file\".")
        file_name = file_name.strip()
        if not file_name.lower().endswith(".pdf"):
            raise SystemExit(
                f"ОШИБКА в {MATERIALS_PATH}: у {label} ({title}) файл «{file_name}» должен быть "
                f"в формате PDF (имя должно заканчиваться на .pdf)."
            )
        if file_name in seen_files:
            raise SystemExit(
                f"ОШИБКА в {MATERIALS_PATH}: файл «{file_name}» указан дважды — {label} и {seen_files[file_name]}."
            )
        seen_files[file_name] = label

        card_id = "list-" + file_name[:-4].replace("_", "-")
        if card_id in seen_card_ids:
            raise SystemExit(
                f"ОШИБКА в {MATERIALS_PATH}: у {label} ({title}) и {seen_card_ids[card_id]} получается "
                f"одинаковый id карточки «{card_id}» (имена файлов отличаются только подчёркиванием/дефисом). "
                f"Переименуйте один из файлов."
            )
        seen_card_ids[card_id] = label

        if not bool(item.get("show", True)):
            continue

        src_path = os.path.join(MATERIALS_SRC_DIR, file_name)
        if not os.path.isfile(src_path):
            raise SystemExit(
                f"ОШИБКА в {MATERIALS_PATH}: у {label} ({title}) указан файл «{file_name}», "
                f"но его нет в папке {MATERIALS_SRC_DIR}/. Проверьте имя файла (регистр букв важен)."
            )
        os.makedirs(MATERIALS_DIR, exist_ok=True)
        shutil.copyfile(src_path, os.path.join(MATERIALS_DIR, file_name))

        raw_labels = item.get("labels") or []
        if not isinstance(raw_labels, list) or not all(isinstance(l, str) and l.strip() for l in raw_labels):
            raise SystemExit(
                f"ОШИБКА в {MATERIALS_PATH}: у {label} ({title}) поле \"labels\" должно быть списком меток."
            )
        item_labels = []
        for lbl in raw_labels:
            lbl = lbl.strip()
            if lbl not in valid_labels:
                print(
                    f"ПРЕДУПРЕЖДЕНИЕ в {MATERIALS_PATH}: у листа «{title}» метка «{lbl}» не входит в список "
                    f"labels в начале файла — проверьте, нет ли опечатки, или допишите метку в этот список."
                )
                continue
            item_labels.append(lbl)

        favorite = bool(item.get("favorite", False))
        video_url = (item.get("video_url") or "").strip()
        video_id = extract_youtube_id(video_url)
        tags = list(item_labels)
        if video_id:
            tags.append("С видео")

        # extra_link_url/extra_link_text — необязательная ссылка на месте
        # «Смотреть видео» (на метку «С видео» не влияет).
        extra_link_url = (item.get("extra_link_url") or "").strip()
        extra_link_text = (item.get("extra_link_text") or "").strip()
        if extra_link_url and not extra_link_text:
            raise SystemExit(
                f"ОШИБКА в {MATERIALS_PATH}: у {label} ({title}) заполнен \"extra_link_url\", "
                f"но не указан \"extra_link_text\" (текст ссылки)."
            )

        materials.append({
            "title": apply_nbsp(title.strip()),
            "description": apply_nbsp(description.strip()),
            "format": f"PDF · {pages} стр.",
            "url": f"{MATERIALS_URL_PREFIX}/{file_name}",
            "video_url": video_url,
            "video_id": video_id,
            "card_id": card_id,
            "labels": tags,
            "favorite": favorite,
            "extra_link_url": extra_link_url,
            "extra_link_text": apply_nbsp(extra_link_text),
        })

    # extra: true — лист в свёрнутом виде скрыт, виден по кнопке
    # «Показать все листы (N)».
    favorites = [m for m in materials if m["favorite"]]
    if len(favorites) > MATERIALS_FAVORITES_MAX:
        print(
            f"ПРЕДУПРЕЖДЕНИЕ в {MATERIALS_PATH}: favorite: true стоит у {len(favorites)} листов, "
            f"а в свёрнутом виде на главной показываются только первые {MATERIALS_FAVORITES_MAX} из них."
        )
    visible = favorites[:MATERIALS_FAVORITES_MAX] if favorites else materials[:MATERIALS_COLLAPSED_DEFAULT]
    visible_ids = {m["card_id"] for m in visible}
    for m in materials:
        m["extra"] = m["card_id"] not in visible_ids

    return materials, labels_order


def _nbsp_lines(items):
    return [apply_topic_nbsp(s.strip()) for s in items if isinstance(s, str) and s.strip()]


def _parse_text_split(block):
    """Общий разбор текстового блока «заголовок слева, текст справа» для
    тематических страниц (используется и для intro, и для expect, и для
    любых будущих блоков такого вида — например на странице про менопаузу).
    bg — необязательный фон секции ("" — белый, "sage" — светло-зелёный).
    lead — крупный вводный абзац шрифтом Alegreya, показывается первым.
    highlight — выделенная курсивом строка без фона (как на странице
    «Потери беременности»). callout — светлая плашка с фоном внутри блока.
    items — список с маркерами сразу после абзацев (последний абзац
    становится подводкой к нему, как «Что может измениться:» на странице «ЭКО»).
    footnote — мелкая серая строка в самом конце блока (например ссылка на
    соседнюю тематическую страницу, как на странице «ЭКО»); можно и список
    строк — они выводятся одним абзацем, каждая с новой строки."""
    paragraphs = _nbsp_lines(block.get("paragraphs") or [])
    heading = (block.get("heading") or "").strip()
    lead = (block.get("lead") or "").strip()
    if not heading or not (paragraphs or lead):
        return None
    result = {
        "heading": apply_topic_nbsp(heading),
        "bg": (block.get("bg") or "").strip(),
        "paragraphs": paragraphs,
    }
    list_items = _nbsp_lines(block.get("items") or [])
    if list_items:
        result["list"] = list_items
    if lead:
        result["lead"] = apply_topic_nbsp(lead)
    highlight = (block.get("highlight") or "").strip()
    if highlight:
        result["highlight"] = apply_topic_nbsp(highlight)
    callout = (block.get("callout") or "").strip()
    if callout:
        result["callout"] = apply_topic_nbsp(callout)
    footnote = block.get("footnote") or []
    result["footnotes"] = _nbsp_lines([footnote] if isinstance(footnote, str) else footnote)
    return result


VIDEO_MORE_LEAD_DEFAULT = "Продолжение серии&nbsp;— в видео"


def _external_link(url, text):
    """Ссылка на внешний адрес (видео на YouTube) — в новой вкладке. Текст
    проходит ту же типографику, что и остальной текст тематических страниц;
    в отличие от [текст](адрес), название может содержать любые скобки."""
    return (f'<a href="{html.escape(url)}" target="_blank" rel="noopener">'
            f'{_topic_typography(text)}</a>')


def _read_topic_file(path, label):
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = yaml.load(f, Loader=SafeLoader)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" (примерно строка {mark.line + 1})" if mark else ""
        raise SystemExit(
            f"ОШИБКА в {path}: файл повреждён{where} — {e}. "
            f"Скорее всего, рядом пропущен отступ, двоеточие или кавычка."
        )
    if not isinstance(raw, dict):
        raise SystemExit(f"ОШИБКА в {label}: файл должен быть блоком с полями (seo, hero, ...).")
    return raw


def load_topics():
    """Загружает тематические страницы из data/topics/*.yaml — одна страница
    на файл, адрес = имя файла (poterya-beremennosti.yaml → /poterya-beremennosti/).
    Каждый раздел страницы необязателен: если данных для него нет, он просто
    не передаётся в шаблон, и topic.html.template его не выводит."""
    if not os.path.isdir(TOPICS_DIR):
        return []

    topics = []
    for file_name in sorted(os.listdir(TOPICS_DIR)):
        if not file_name.endswith(".yaml"):
            continue
        path = os.path.join(TOPICS_DIR, file_name)
        slug = file_name[:-len(".yaml")]
        label = f"тематическая страница «{slug}» ({path})"

        raw = _read_topic_file(path, label)
        # Страницы-подборки (type: practices) собирает load_practice_pages().
        if raw.get("type") == "practices":
            continue

        seo = raw.get("seo") or {}
        hero = raw.get("hero") or {}
        if not isinstance(seo.get("title"), str) or not seo["title"].strip():
            raise SystemExit(f"ОШИБКА в {label}: не указан seo.title.")
        if not isinstance(seo.get("description"), str) or not seo["description"].strip():
            raise SystemExit(f"ОШИБКА в {label}: не указан seo.description.")
        if not isinstance(hero.get("h1"), str) or not hero["h1"].strip():
            raise SystemExit(f"ОШИБКА в {label}: не указан hero.h1.")
        breadcrumb = (raw.get("breadcrumb") or "").strip()
        if not breadcrumb:
            raise SystemExit(f"ОШИБКА в {label}: не указан breadcrumb (название в хлебных крошках).")
        zapis = raw.get("zapis") or {}
        if not isinstance(zapis.get("lead"), str) or not zapis["lead"].strip():
            raise SystemExit(f"ОШИБКА в {label}: не указан zapis.lead.")

        topic = {
            "slug": slug,
            # articles_group — ключ группы из data/stati-hub.yaml для строки
            # «Все статьи по теме →» (проверка и счёт статей — после загрузки статей).
            "articles_group": str(raw.get("articles_group") or "").strip(),
            "seo_title": apply_topic_nbsp(seo["title"].strip()),
            "seo_description": apply_topic_nbsp(seo["description"].strip()),
            "breadcrumb": apply_topic_nbsp(breadcrumb),
            "hero": {
                "h1": apply_topic_nbsp(hero["h1"].strip()),
                "lead": apply_topic_nbsp((hero.get("lead") or "").strip()),
                "lead_soft": apply_topic_nbsp((hero.get("lead_soft") or "").strip()),
                "photo_alt": apply_topic_nbsp((hero.get("photo_alt") or "Екатерина Заикина").strip()),
            },
            "warning": apply_topic_nbsp((raw.get("warning") or "").strip()),
            "zapis": {
                "lead": apply_topic_nbsp(zapis["lead"].strip()),
                "note": apply_topic_nbsp((zapis.get("note") or "").strip()),
                "bg": (zapis.get("bg") or "").strip(),
            },
        }

        intro_block = _parse_text_split(raw.get("intro") or {})
        if intro_block:
            topic["intro"] = intro_block

        expect_block = _parse_text_split(raw.get("expect") or {})
        if expect_block:
            topic["expect"] = expect_block

        topics_block = raw.get("topics") or {}
        raw_items = topics_block.get("items") or []
        if (topics_block.get("heading") or "").strip() and raw_items:
            parsed_items = []
            for item in raw_items:
                title = (item.get("title") or "").strip()
                if not title:
                    raise SystemExit(f"ОШИБКА в {label}: у одной из карточек topics.items не указан title.")
                # url — необязательная ссылка: вся карточка ведёт на другую
                # страницу сайта, внизу «Подробнее →» (как карточки на главной).
                parsed_items.append({
                    "title": apply_topic_nbsp(title),
                    "sub": apply_topic_nbsp((item.get("sub") or "").strip()),
                    "url": (item.get("url") or "").strip(),
                })
            # note — строка под карточками; можно и список строк — они
            # выводятся одним абзацем, каждая с новой строки.
            note = topics_block.get("note") or []
            topic["topics_block"] = {
                "heading": apply_topic_nbsp(topics_block["heading"].strip()),
                "cards": parsed_items,
                "notes": _nbsp_lines([note] if isinstance(note, str) else note),
                "note_style": (topics_block.get("note_style") or "").strip(),
            }

        steps_block = raw.get("steps") or {}
        raw_steps = steps_block.get("items") or []
        if (steps_block.get("heading") or "").strip() and raw_steps:
            parsed_steps = []
            for item in raw_steps:
                title = (item.get("title") or "").strip()
                text = (item.get("text") or "").strip()
                if not title or not text:
                    raise SystemExit(f"ОШИБКА в {label}: у одного из шагов steps.items не указан title или text.")
                # link_line — необязательная строка-ссылка под текстом шага.
                parsed_steps.append({
                    "title": apply_topic_nbsp(title),
                    "text": apply_topic_nbsp(text),
                    "link_line": apply_topic_nbsp((item.get("link_line") or "").strip()),
                })
            topic["steps"] = {
                "heading": apply_topic_nbsp(steps_block["heading"].strip()),
                "list": parsed_steps,
                "footnote_text": apply_topic_nbsp((steps_block.get("footnote_text") or "").strip()),
                "footnote_url": (steps_block.get("footnote_url") or "").strip(),
            }

        medical = raw.get("medical_note") or {}
        medical_items = _nbsp_lines(medical.get("items") or [])
        if (medical.get("heading") or "").strip() and medical_items:
            topic["medical_note"] = {
                "heading": apply_topic_nbsp(medical["heading"].strip()),
                "intro": apply_topic_nbsp((medical.get("intro") or "").strip()),
                "list": medical_items,
                "extra": apply_topic_nbsp((medical.get("extra") or "").strip()),
                "crisis": apply_topic_nbsp((medical.get("crisis") or "").strip()),
            }

        video = raw.get("video") or {}
        video_url = (video.get("url") or "").strip()
        if video_url:
            video_id = extract_youtube_id(video_url)
            if not video_id:
                raise SystemExit(
                    f"ОШИБКА в {label}: у video.url ({video_url}) не получилось распознать ссылку на YouTube."
                )
            topic["video"] = {
                "id": video_id,
                "thumb": video_thumb(video_id),
                "title": apply_topic_nbsp((video.get("title") or "").strip()),
                "description": apply_topic_nbsp((video.get("description") or "").strip()),
            }
            # article — адрес статьи к этому видео (/video/<имя>/): строка
            # «Прочитать текстом →» под описанием видео, та же вкладка.
            article = (video.get("article") or "").strip()
            if article:
                topic["video"]["article"] = article
            # more_url/more_title/more_lead — строка-ссылка на продолжение
            # серии под видео; пустой more_url — строки нет.
            more_url = (video.get("more_url") or "").strip()
            if more_url:
                more_lead = (video.get("more_lead") or "").strip() or VIDEO_MORE_LEAD_DEFAULT
                more_title = (video.get("more_title") or "").strip()
                topic["video"]["more"] = _external_link(more_url, f"{more_lead} «{more_title}»&nbsp;→")
                # more_article — адрес статьи к этому следующему видео: строка
                # «Прочитать текстом →» под ним, та же вкладка; без more_url не выводится.
                more_article = (video.get("more_article") or "").strip()
                if more_article:
                    topic["video"]["more_article"] = more_article

        faq = raw.get("faq") or {}
        raw_faq = faq.get("items") or []
        if (faq.get("heading") or "").strip() and raw_faq:
            parsed_faq = []
            for item in raw_faq:
                q = (item.get("q") or "").strip()
                a = (item.get("a") or "").strip()
                if not q or not a:
                    raise SystemExit(f"ОШИБКА в {label}: у одного из вопросов faq.items не указан q или a.")
                # if_video — продолжение ответа, которое показывается, только
                # когда на странице есть блок «Видео» (заполнен video.url).
                if_video = (item.get("if_video") or "").strip()
                if if_video and "video" in topic:
                    a = f"{a} {if_video}"
                parsed_item = {"q": apply_topic_nbsp(q), "a": apply_topic_nbsp(a)}
                # more_video_url/more_video_title — отдельная строка в конце
                # ответа со ссылкой на другое видео; пустой url — строки нет.
                more_video_url = (item.get("more_video_url") or "").strip()
                if more_video_url:
                    more_video_title = (item.get("more_video_title") or "").strip()
                    parsed_item["more"] = "Подробнее&nbsp;— в видео " + _external_link(
                        more_video_url, f"«{more_video_title}»&nbsp;→"
                    )
                # more_article_url/more_article_title — строка со ссылкой на
                # статью к видео (/video/<имя>/), после строки про видео, та же вкладка.
                more_article_url = (item.get("more_article_url") or "").strip()
                if more_article_url:
                    more_article_title = (item.get("more_article_title") or "").strip()
                    parsed_item["more_article"] = (
                        f'Подробнее&nbsp;— в статье <a href="{html.escape(more_article_url)}">'
                        f'{_topic_typography(f"«{more_article_title}»&nbsp;→")}</a>'
                    )
                    parsed_item["more_article_url"] = more_article_url
                parsed_faq.append(parsed_item)
            topic["faq"] = {"heading": apply_topic_nbsp(faq["heading"].strip()), "list": parsed_faq}

        topics.append(topic)

    return topics


# Блок «Записаться на консультацию» на страницах-подборках — тот же, что на
# тематических страницах (там он задаётся в zapis каждого data/topics/*.yaml).
PRACTICES_ZAPIS = {
    "lead": "Напишите, с чем хотели бы прийти (можно в двух словах) и какое время вам удобно. "
            "Я отвечу в течение одного рабочего дня. Я не служба экстренной помощи: если сейчас "
            "очень тяжело, обратитесь к врачу или в местную экстренную службу.",
    "note": "Перед первой встречей я пришлю информированное согласие. Правило 24 часов и подробности&nbsp;—",
    "bg": "lavender",
}

BOLD_RE = re.compile(r"\*\*(.+?)\*\*")


def _practice_text(text):
    """Текст страницы-подборки: типографика и ссылки как на тематических
    страницах плюс **жирное начало**."""
    return BOLD_RE.sub(r"<strong>\1</strong>", apply_topic_nbsp((text or "").strip()))


def _practice_video(block, label, where):
    """Длинное видео в оформлении блока «Видео» тематических страниц;
    пустой url — None (блок не выводится)."""
    block = block or {}
    url = (block.get("url") or "").strip()
    if not url:
        return None
    video_id = extract_youtube_id(url)
    if not video_id:
        raise SystemExit(f"ОШИБКА в {label}: у {where}.url ({url}) не получилось распознать ссылку на YouTube.")
    return {
        "id": video_id,
        "thumb": video_thumb(video_id),
        "title": _practice_text(block.get("title")),
        "description": _practice_text(block.get("description")),
        # article — адрес статьи к видео: строка «Прочитать текстом →».
        "article": (block.get("article") or "").strip(),
    }


def load_practice_pages(materials):
    """Страницы-подборки практик (data/topics/*.yaml с type: practices) —
    свой шаблон practices.html.template, общие с тематическими страницами
    шапка, первый экран, блок записи и подвал. Листы берутся из materials
    по метке sheets.label."""
    if not os.path.isdir(TOPICS_DIR):
        return []
    pages = []
    for file_name in sorted(os.listdir(TOPICS_DIR)):
        if not file_name.endswith(".yaml"):
            continue
        path = os.path.join(TOPICS_DIR, file_name)
        slug = file_name[:-len(".yaml")]
        label = f"страница-подборка «{slug}» ({path})"
        raw = _read_topic_file(path, label)
        if raw.get("type") != "practices":
            continue

        seo = raw.get("seo") or {}
        hero = raw.get("hero") or {}
        breadcrumb = (raw.get("breadcrumb") or "").strip()
        for value, name in ((seo.get("title"), "seo.title"), (seo.get("description"), "seo.description"),
                            (hero.get("h1"), "hero.h1"), (breadcrumb, "breadcrumb")):
            if not isinstance(value, str) or not value.strip():
                raise SystemExit(f"ОШИБКА в {label}: не указан {name}.")

        page = {
            "slug": slug,
            "seo_title": apply_topic_nbsp(seo["title"].strip()),
            "seo_description": apply_topic_nbsp(seo["description"].strip()),
            "breadcrumb": apply_topic_nbsp(breadcrumb),
            "hero": {
                "h1": apply_topic_nbsp(hero["h1"].strip()),
                "lead": _practice_text(hero.get("lead")),
                "lead_soft": _practice_text(hero.get("lead_soft")),
                "image": (hero.get("image") or "").strip(),
                "photo_alt": apply_topic_nbsp((hero.get("photo_alt") or "Екатерина Заикина").strip()),
            },
            "zapis": {k: apply_topic_nbsp(v) if k != "bg" else v for k, v in PRACTICES_ZAPIS.items()},
        }

        intro = raw.get("intro") or {}
        if (intro.get("heading") or "").strip():
            how = intro.get("how_to_use") or {}
            page["intro"] = {
                "heading": _practice_text(intro["heading"]),
                "paragraphs": [_practice_text(p) for p in intro.get("paragraphs") or [] if (p or "").strip()],
                "how_title": _practice_text(how.get("title")),
                "how_items": [_practice_text(i) for i in how.get("items") or [] if (i or "").strip()],
                "video": _practice_video(intro.get("video"), label, "intro.video"),
            }

        medical = raw.get("medical_note") or {}
        if (medical.get("heading") or "").strip() and medical.get("items"):
            page["medical_note"] = {
                "heading": _practice_text(medical["heading"]),
                "intro": _practice_text(medical.get("intro")),
                "list": [_practice_text(i) for i in medical["items"] if (i or "").strip()],
                "footnote": _practice_text(medical.get("footnote")),
            }

        practices = raw.get("practices") or {}
        situations = []
        for sit in practices.get("situations") or []:
            title = (sit.get("title") or "").strip()
            if not title:
                raise SystemExit(f"ОШИБКА в {label}: у одной из ситуаций practices.situations не указан title.")
            items = []
            for pr in sit.get("practices") or []:
                name = (pr.get("name") or "").strip()
                text = (pr.get("text") or "").strip()
                if not name or not text:
                    raise SystemExit(f"ОШИБКА в {label}: у одной из практик в «{title}» не указан name или text.")
                item = {"name": _practice_text(name), "text": _practice_text(text)}
                # video_url — свой Short у практики; пусто — ролика нет.
                video_url = (pr.get("video_url") or "").strip()
                if video_url:
                    video_id = extract_youtube_id(video_url)
                    if not video_id:
                        raise SystemExit(
                            f"ОШИБКА в {label}: у практики «{name}» video_url ({video_url}) — "
                            f"не получилось распознать ссылку на YouTube."
                        )
                    item["video"] = {"id": video_id, "thumb": video_thumb(video_id),
                                     "title": _practice_text(pr.get("video_title"))}
                items.append(item)
            note_box = sit.get("note_box") or {}
            situations.append({
                "title": _practice_text(title),
                "caption": _practice_text(sit.get("caption")),
                "practices": items,
                "note_title": _practice_text(note_box.get("title")),
                "note_text": _practice_text(note_box.get("text")),
                "footnote": _practice_text(sit.get("footnote")),
            })
        if (practices.get("heading") or "").strip() and situations:
            page["practices"] = {
                "heading": _practice_text(practices["heading"]),
                "situations": situations,
                "footnote": _practice_text(practices.get("footnote")),
            }

        # Отдельное видео между практиками и «Тёплым одеялом»; пустой
        # video.url — блока нет целиком, вместе с заголовком.
        wait_video = raw.get("wait_video") or {}
        video = _practice_video(wait_video.get("video"), label, "wait_video.video")
        if video:
            page["wait_video"] = {"heading": _practice_text(wait_video.get("heading")), "video": video}

        blanket = raw.get("warm_blanket") or {}
        if (blanket.get("heading") or "").strip():
            page["warm_blanket"] = {
                "id": (blanket.get("id") or "").strip(),
                "heading": _practice_text(blanket["heading"]),
                "text": _practice_text(blanket.get("text")),
                "small_note": _practice_text(blanket.get("small_note")),
                "video": _practice_video(blanket.get("video"), label, "warm_blanket.video"),
                "footnote": _practice_text(blanket.get("footnote")),
            }

        sheets = raw.get("sheets") or {}
        sheet_label = (sheets.get("label") or "").strip()
        if (sheets.get("heading") or "").strip() and sheet_label:
            cards = [m for m in materials if sheet_label in m["labels"]]
            if not cards:
                print(f"ПРЕДУПРЕЖДЕНИЕ в {label}: в data/materials.yaml нет листов с меткой «{sheet_label}» — "
                      f"блок «{sheets['heading'].strip()}» не показан.")
            else:
                page["sheets"] = {"heading": _practice_text(sheets["heading"]), "cards": cards}

        invite = raw.get("invite") or {}
        if (invite.get("heading") or "").strip():
            page["invite"] = {
                "heading": _practice_text(invite["heading"]),
                "paragraphs": [_practice_text(p) for p in invite.get("paragraphs") or [] if (p or "").strip()],
                "more": _practice_text(invite.get("more")),
                "note": _practice_text(invite.get("note")),
            }

        pages.append(page)
    return pages


# Статьи: к видео (data/video/*.yaml) — адрес /video/<имя файла>/,
# без видео (data/stati/*.yaml) — адрес /stati/<имя файла>/. Шаблон один.
ARTICLE_KEYS = {
    "show", "crumb", "parent", "title", "description", "h1", "intro",
    "video_url", "video_name", "video_description", "upload_date", "duration",
    "video_caption", "sections", "end_heading", "related", "cta",
    "card_text", "card_title", "topic", "published", "figures",
}
ARTICLE_REQUIRED = ("crumb", "title", "description", "h1", "sections", "card_text", "topic")
# Папки статей: (папка, начало адреса, название в сообщениях сборки,
# дополнительное обязательное поле).
ARTICLE_DIRS = (
    (VIDEO_ARTICLES_DIR, "video", "статья к видео", "video_url"),
    (STATI_DIR, "stati", "статья", "published"),
)
CARD_TEXT_MAX = 140
ARTICLE_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
PUBLISHED_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STATI_HUB_KEYS = {"title", "description", "intro", "cta", "groups"}
PROFILE_IMAGE = "/resources/profile.png"
PROFILE_IMAGE_SIZE = (700, 700)
VIDEO_THUMB_SIZE = (480, 360)  # hqdefault.jpg
# upload_date: дата и время выхода видео с часовым поясом (ISO 8601), например
# 2026-11-02T11:45:06+00:00; просто дата тоже принимается, но с предупреждением —
# Google в проверке расширенных результатов просит время и часовой пояс.
UPLOAD_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:\d{2}))?$")
DURATION_RE = re.compile(r"^P(?:\d+D)?(?:T(?=\d)(?:\d+H)?(?:\d+M)?(?:\d+S)?)?$")
# Тире после пробела в тексте статьи — неразрывный пробел перед ним, чтобы
# тире не начинало строку (на тематических страницах его ставят вручную).
DASH_RE = re.compile(r" +—")


# Схемы в тексте статьи (figures): файл лежит на самом сайте, в public/
# (например public/resources/figures/tri-chasti.svg → src "/resources/figures/tri-chasti.svg").
FIGURE_KEYS = {"src", "alt", "caption", "after", "width", "height"}
FIGURE_EXTS = (".svg", ".png", ".webp")
SVG_SIZE_RE = re.compile(r'<svg\b[^>]*>', re.S)


def _figure_size(path):
    """Размеры картинки в пикселях: у SVG — width/height или viewBox, у PNG/WebP — из файла."""
    if path.endswith(".svg"):
        with open(path, encoding="utf-8") as f:
            tag = SVG_SIZE_RE.search(f.read())
        tag = tag.group(0) if tag else ""
        attrs = dict(re.findall(r'\b(width|height|viewBox)="([^"]*)"', tag))
        try:
            return (round(float(attrs["width"].removesuffix("px"))),
                    round(float(attrs["height"].removesuffix("px"))))
        except (KeyError, ValueError):
            pass
        box = attrs.get("viewBox", "").replace(",", " ").split()
        if len(box) == 4:
            return round(float(box[2])), round(float(box[3]))
        return None
    with Image.open(path) as img:
        return img.size


def _article_figures(raw, sections, label):
    """figures: [{src, alt, caption, after: {section, paragraph}, width?, height?}].
    Схема встаёт после абзаца номер paragraph (считая с 1) в разделе с заголовком
    section — так привязка не сбивается, если поменять порядок абзацев в других
    разделах. Возвращает {номер раздела: {номер абзаца: [схемы]}}."""
    placed = {}
    for i, fig in enumerate(raw.get("figures") or [], start=1):
        where = f"figures[{i}]"
        if not isinstance(fig, dict):
            raise SystemExit(f"ОШИБКА в {label}: схема №{i} в figures должна быть блоком с src, alt, caption и after.")
        _warn_unknown_keys(fig, FIGURE_KEYS, label, f"{where}.")
        for key in ("src", "alt", "caption", "after"):
            if not str(fig.get(key) or "").strip():
                raise SystemExit(
                    f"ОШИБКА в {label}: у схемы №{i} в figures не заполнено поле {key}. "
                    f"Без описания (alt) и подписи (caption) схему не выводим."
                )
        src = str(fig["src"]).strip()
        path = os.path.join("public", src.lstrip("/"))
        if not src.startswith("/") or not src.lower().endswith(FIGURE_EXTS):
            raise SystemExit(
                f"ОШИБКА в {label}: src схемы №{i} ({src}) — путь к файлу на сайте, начинается с «/» "
                f"и заканчивается на .svg, .png или .webp, например \"/resources/figures/tri-chasti.svg\"."
            )
        if not os.path.isfile(path):
            raise SystemExit(f"ОШИБКА в {label}: файла схемы №{i} нет — ожидается {path}.")

        after = fig["after"]
        if not isinstance(after, dict) or not str(after.get("section") or "").strip() or not after.get("paragraph"):
            raise SystemExit(
                f"ОШИБКА в {label}: after у схемы №{i} — заголовок раздела и номер абзаца в нём, например:\n"
                f"    after:\n      section: \"Три части за столом переговоров\"\n      paragraph: 3"
            )
        _warn_unknown_keys(after, {"section", "paragraph"}, label, f"{where}.after.")
        heading = _article_text(str(after["section"]))
        index = next((n for n, sec in enumerate(sections) if sec["heading"] == heading), None)
        if index is None:
            raise SystemExit(
                f"ОШИБКА в {label}: раздела «{after['section']}» (after у схемы №{i}) нет в sections — "
                f"заголовок нужно скопировать точно."
            )
        count = len(sections[index]["paragraphs"])
        paragraph = after["paragraph"]
        if not isinstance(paragraph, int) or isinstance(paragraph, bool) or not 1 <= paragraph <= count:
            raise SystemExit(
                f"ОШИБКА в {label}: paragraph у схемы №{i} ({paragraph}) — номер абзаца от 1 до {count} "
                f"в разделе «{after['section']}»."
            )

        width, height = fig.get("width"), fig.get("height")
        if not width or not height:
            size = _figure_size(path)
            if not size:
                raise SystemExit(
                    f"ОШИБКА в {label}: не получилось узнать размеры схемы №{i} ({src}) — "
                    f"укажите width и height в пикселях."
                )
            width, height = size
        placed.setdefault(index, {}).setdefault(paragraph, []).append({
            "src": html.escape(src),
            "alt": html.escape(_plain(fig["alt"])),
            "caption": _article_text(str(fig["caption"])),
            "width": int(width),
            "height": int(height),
        })
    return placed


def _article_text(text):
    return apply_topic_nbsp(DASH_RE.sub("&nbsp;—", (text or "").strip()))


def _plain(text):
    """Текст для <head> и JSON-LD: только обычные пробелы."""
    return re.sub(r"\s+", " ", str(text or "").replace("&nbsp;", " ")).strip()


def _warn_unknown_keys(block, allowed, label, where):
    for key in block:
        if key not in allowed:
            print(f"ПРЕДУПРЕЖДЕНИЕ в {label}: незнакомый ключ «{where}{key}» — он не выводится. "
                  f"Проверьте, нет ли опечатки.")


def _article_date(value, label, field):
    """published (YYYY-MM-DD) статьи без видео — дата для Article и порядка
    карточек на /stati/. YAML без кавычек отдаёт её как date."""
    if isinstance(value, datetime.date):
        value = value.isoformat()
    value = str(value or "").strip()
    try:
        if not PUBLISHED_RE.match(value):
            raise ValueError
        datetime.date.fromisoformat(value)
    except ValueError:
        raise SystemExit(
            f"ОШИБКА в {label}: {field} ({value}) должен быть датой публикации в виде "
            f"ГГГГ-ММ-ДД, например \"2026-11-14\"."
        )
    return value


def _sort_moment(value):
    """Момент времени для сортировки карточек (дата без времени — полночь UTC)."""
    if not value:
        return datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    moment = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return moment


def load_stati_hub():
    """Тексты страницы /stati/ и список групп (data/stati-hub.yaml)."""
    label = f"страница «Статьи» ({STATI_HUB_PATH})"
    raw = _read_topic_file(STATI_HUB_PATH, label)
    _warn_unknown_keys(raw, STATI_HUB_KEYS, label, "")
    for key in ("title", "description", "groups"):
        if not raw.get(key):
            raise SystemExit(f"ОШИБКА в {label}: не заполнено обязательное поле {key}.")
    groups = []
    for i, group in enumerate(raw["groups"], start=1):
        if not isinstance(group, dict):
            raise SystemExit(f"ОШИБКА в {label}: группа №{i} в groups должна быть блоком с key и heading.")
        _warn_unknown_keys(group, {"key", "heading"}, label, f"groups[{i}].")
        key = str(group.get("key") or "").strip()
        heading = (group.get("heading") or "").strip()
        if not key or not heading:
            raise SystemExit(f"ОШИБКА в {label}: у группы №{i} в groups не указан key или heading.")
        if any(g["key"] == key for g in groups):
            raise SystemExit(f"ОШИБКА в {label}: ключ группы «{key}» повторяется.")
        groups.append({"key": key, "heading": _article_text(heading)})
    return {
        "slug": "stati",
        "seo_title": html.escape(_plain(raw["title"])),
        "seo_description": html.escape(_plain(raw["description"])),
        "crumbs": [{"name": "Статьи", "plain": "Статьи", "url": "/stati/"}],
        "intro": [_article_text(p) for p in raw.get("intro") or [] if (p or "").strip()],
        "cta": _article_text(raw.get("cta")),
        "groups": groups,
    }


def load_video_articles(site_url, topic_keys):
    """Статьи: один файл data/video/<имя>.yaml — одна страница /video/<имя>/,
    один файл data/stati/<имя>.yaml — одна страница /stati/<имя>/ (шаблон
    article.html.template у обеих). Без video_url (это можно только в
    data/stati/) блока видео нет, вместо VideoObject — Article. show: false —
    страница не собирается и не попадает ни в sitemap, ни на /stati/.
    Необязательные блоки без данных не выводятся."""
    articles = []
    seen = {}
    for articles_dir, prefix, kind, extra_required in ARTICLE_DIRS:
        if not os.path.isdir(articles_dir):
            continue
        for file_name in sorted(os.listdir(articles_dir)):
            if not file_name.endswith((".yaml", ".yml")):
                continue
            path = os.path.join(articles_dir, file_name)
            name = file_name.rsplit(".", 1)[0]
            label = f"{kind} «{name}» ({path})"
            if not ARTICLE_SLUG_RE.match(name):
                raise SystemExit(
                    f"ОШИБКА в {label}: имя файла — это адрес страницы, в нём можно только "
                    f"строчные латинские буквы, цифры и дефис (например psihosomatika.yaml)."
                )
            slug = f"{prefix}/{name}"
            if slug in seen:
                raise SystemExit(f"ОШИБКА: адрес /{slug}/ повторяется — файлы {seen[slug]} и {path}.")
            seen[slug] = path

            raw = _read_topic_file(path, label)
            if raw.get("show") is False:
                continue
            _warn_unknown_keys(raw, ARTICLE_KEYS, label, "")
            for key in ARTICLE_REQUIRED + (extra_required,):
                if not raw.get(key):
                    raise SystemExit(f"ОШИБКА в {label}: не заполнено обязательное поле {key}.")
            crumb = (raw.get("crumb") or "").strip()
            if not crumb:
                raise SystemExit(f"ОШИБКА в {label}: не указан crumb (название в хлебных крошках).")

            topic = str(raw["topic"]).strip()
            if topic not in topic_keys:
                raise SystemExit(
                    f"ОШИБКА в {label}: topic ({topic}) — такой группы нет в {STATI_HUB_PATH}. "
                    f"Можно: {', '.join(topic_keys)}."
                )
            card_text = _plain(raw["card_text"])
            if len(card_text) > CARD_TEXT_MAX:
                print(f"ПРЕДУПРЕЖДЕНИЕ в {label}: card_text длиннее {CARD_TEXT_MAX} знаков "
                      f"({len(card_text)}) — карточка на /stati/ выйдет слишком длинной.")
            published = ""
            if prefix == "stati":
                published = _article_date(raw["published"], label, "published")
            elif raw.get("published"):
                print(f"ПРЕДУПРЕЖДЕНИЕ в {label}: published у статьи к видео не используется — "
                      f"дата берётся из upload_date.")

            video_url = str(raw.get("video_url") or "").strip()
            video_id = ""
            if video_url:
                video_id = extract_youtube_id(video_url)
                if not video_id or is_shorts_url(video_url):
                    raise SystemExit(
                        f"ОШИБКА в {label}: video_url ({video_url}) — не получилось распознать ссылку на видео "
                        f"YouTube. Подходят ссылки вида https://youtu.be/ID и https://www.youtube.com/watch?v=ID."
                    )

            crumbs = []
            parent = raw.get("parent") or {}
            if parent:
                _warn_unknown_keys(parent, {"name", "url"}, label, "parent.")
                if not (parent.get("name") or "").strip() or not (parent.get("url") or "").strip():
                    raise SystemExit(f"ОШИБКА в {label}: у parent должны быть заполнены и name, и url.")
                crumbs.append({"name": apply_topic_nbsp(parent["name"].strip()),
                               "plain": _plain(parent["name"]),
                               "url": parent["url"].strip()})
            crumbs.append({"name": apply_topic_nbsp(crumb), "plain": _plain(crumb), "url": f"/{slug}/"})

            sections = []
            for i, sec in enumerate(raw["sections"], start=1):
                if not isinstance(sec, dict):
                    raise SystemExit(f"ОШИБКА в {label}: раздел №{i} в sections должен быть блоком с heading и paragraphs.")
                _warn_unknown_keys(sec, {"heading", "paragraphs"}, label, f"sections[{i}].")
                heading = (sec.get("heading") or "").strip()
                paragraphs = [_article_text(p) for p in sec.get("paragraphs") or [] if (p or "").strip()]
                if not heading or not paragraphs:
                    raise SystemExit(f"ОШИБКА в {label}: у раздела №{i} в sections не указан heading или paragraphs.")
                sections.append({"heading": _article_text(heading), "paragraphs": paragraphs})
            for index, figures in _article_figures(raw, sections, label).items():
                sections[index]["figures"] = figures

            related = []
            for i, rel in enumerate(raw.get("related") or [], start=1):
                # Строка целиком, ссылки в ней — [текст](адрес): так можно
                # поставить ссылку в середину строки или две ссылки в одну.
                if isinstance(rel, str):
                    if rel.strip():
                        related.append(_article_text(rel))
                    continue
                _warn_unknown_keys(rel, {"text", "link_text", "url", "new_tab"}, label, f"related[{i}].")
                url = (rel.get("url") or "").strip()
                link_text = (rel.get("link_text") or "").strip()
                if not url or not link_text:
                    raise SystemExit(f"ОШИБКА в {label}: у строки №{i} в related не указан url или link_text.")
                target = ' target="_blank" rel="noopener"' if rel.get("new_tab") else ""
                link = (f'<a href="{html.escape(url)}"{target}>'
                        f'{_topic_typography(DASH_RE.sub("&nbsp;—", link_text))}&nbsp;→</a>')
                text = _article_text(rel.get("text"))
                related.append(f"{text} {link}" if text else link)

            # Разметка для поисковиков. У статьи с видео — VideoObject; без
            # upload_date (обязательное поле у Google) блок не выводится — дату
            # не угадываем. У статьи без видео — Article с датой published.
            author = {"@type": "Person", "name": "Екатерина Заикина", "url": f"{site_url}/"}
            upload_date = ""
            ld = ""
            if video_id:
                upload_date = raw.get("upload_date")
                if isinstance(upload_date, datetime.date):
                    upload_date = upload_date.isoformat()
                upload_date = str(upload_date or "").strip()
                if not upload_date:
                    print(f"ПРЕДУПРЕЖДЕНИЕ в {label}: не заполнен upload_date (дата и время выхода видео, "
                          f"например 2026-11-02T11:45:06+00:00) — "
                          f"разметка VideoObject для поисковиков не выводится.")
                else:
                    try:
                        if not UPLOAD_DATE_RE.match(upload_date):
                            raise ValueError
                        datetime.datetime.fromisoformat(upload_date.replace("Z", "+00:00"))
                    except ValueError:
                        raise SystemExit(
                            f"ОШИБКА в {label}: upload_date ({upload_date}) должен быть датой и временем выхода видео "
                            f"с часовым поясом, например \"2026-11-02T11:45:06+00:00\" (в кавычках)."
                        )
                    if "T" not in upload_date:
                        print(f"ПРЕДУПРЕЖДЕНИЕ в {label}: в upload_date ({upload_date}) только дата — Google просит "
                              f"и время с часовым поясом, например \"{upload_date}T11:45:06+00:00\".")
                    video_obj = {
                        "@context": "https://schema.org",
                        "@type": "VideoObject",
                        "name": _plain(raw.get("video_name") or raw["h1"]),
                        "description": _plain(raw.get("video_description") or raw["description"]),
                        "thumbnailUrl": [f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"],
                        "uploadDate": upload_date,
                    }
                    duration = str(raw.get("duration") or "").strip()
                    if duration:
                        if not DURATION_RE.match(duration) or duration in ("P", "PT"):
                            print(f"ПРЕДУПРЕЖДЕНИЕ в {label}: duration ({duration}) не в формате ISO 8601 "
                                  f"(например PT5M42S) — в разметку не попадает.")
                        else:
                            video_obj["duration"] = duration
                    video_obj.update({
                        "embedUrl": f"https://www.youtube.com/embed/{video_id}",
                        "inLanguage": "ru",
                        "author": author,
                    })
                    ld = json.dumps(video_obj, ensure_ascii=False, indent=4).replace("</", "<\\/")
            else:
                article_obj = {
                    "@context": "https://schema.org",
                    "@type": "Article",
                    "headline": _plain(raw["h1"]),
                    "datePublished": published,
                    "author": author,
                    "inLanguage": "ru",
                    "mainEntityOfPage": f"{site_url}/{slug}/",
                }
                ld = json.dumps(article_obj, ensure_ascii=False, indent=4).replace("</", "<\\/")

            if video_id:
                og_image = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                og_image_size = VIDEO_THUMB_SIZE
                video = {"id": video_id, "thumb": video_thumb(video_id),
                         "title": html.escape(_plain(raw.get("video_name") or raw["h1"]))}
            else:
                og_image = f"{site_url}{PROFILE_IMAGE}"
                og_image_size = PROFILE_IMAGE_SIZE
                video = None

            articles.append({
                "slug": slug,
                "seo_title": html.escape(_plain(raw["title"])),
                "seo_description": html.escape(_plain(raw["description"])),
                "crumbs": crumbs,
                "og_image": og_image,
                "og_image_size": og_image_size,
                "h1": _article_text(raw["h1"]),
                "intro": [_article_text(p) for p in raw.get("intro") or [] if (p or "").strip()],
                "video": video,
                "video_caption": _article_text(raw.get("video_caption")) if video else "",
                "ld": ld,
                "sections": sections,
                # Заголовок концовки (над related и cta), если нужен.
                "end_heading": _article_text(raw.get("end_heading")),
                "related": related,
                # cta — одна строка или список абзацев.
                "cta": [_article_text(p) for p in
                        (raw.get("cta") if isinstance(raw.get("cta"), list) else [raw.get("cta")])
                        if (p or "").strip()],
                # Для карточки на /stati/.
                "topic": topic,
                "card_title": _article_text(raw.get("card_title") or raw["h1"]),
                "card_text": _article_text(raw["card_text"]),
                "sort_moment": _sort_moment(published if prefix == "stati" else upload_date),
            })
    return articles


environment = Environment(loader=FileSystemLoader("."))
# Для <head> (title/meta content) нужен обычный пробел, а не &nbsp; — неразрывные
# пробелы там не видны пользователю и не нужны, но могут случайно попасть в seo-текст
# через apply_nbsp(). Фильтр подчищает и настоящий символ U+00A0, и буквальную
# строку "&nbsp;", если она когда-нибудь попадёт в данные.
environment.filters["plain_space"] = lambda text: (text or "").replace(" ", " ").replace("&nbsp;", " ")


def plain_head(page_html):
    """Страховка поверх plain_space: перед записью любой страницы убирает
    &nbsp; и U+00A0 из всего <head> (title, meta, JSON-LD), даже если они
    пришли из шаблона или settings.yaml. Текст страницы (<body>) не трогается."""
    head, sep, body = page_html.partition("</head>")
    if not sep:
        return page_html
    return environment.filters["plain_space"](head) + sep + body

settings = yaml.load(open("settings.yaml"), Loader=SafeLoader)
today = datetime.date.today()

with open("public/favicon.ico", "rb") as f:
    favicon_v = hashlib.md5(f.read()).hexdigest()[:8]

videos_json = load_videos()
education = load_education()
materials, materials_labels_order = load_materials()
topics = load_topics()
practice_pages = load_practice_pages(materials)
topic_slugs = {t["slug"] for t in topics}
environment.globals["footer_topics"] = [
    {"text": apply_nbsp(text), "url": f"/{slug}/"} for text, slug in FOOTER_TOPICS if slug in topic_slugs
]
stati_hub = load_stati_hub()
video_articles = load_video_articles(settings["site_url"], [g["key"] for g in stati_hub["groups"]])

# Строка «Все статьи по теме →» на тематической странице: ведёт на группу
# /stati/#<ключ>, только если в группе две и больше статей с show: true.
group_keys = {g["key"] for g in stati_hub["groups"]}
for topic in topics:
    group = topic["articles_group"]
    if not group:
        continue
    if group not in group_keys:
        raise SystemExit(
            f"ОШИБКА в data/topics/{topic['slug']}.yaml: articles_group «{group}» — такой группы нет "
            f"в {STATI_HUB_PATH}. Возможные значения: {', '.join(g['key'] for g in stati_hub['groups'])}."
        )
    if sum(1 for a in video_articles if a["topic"] == group) >= 2:
        topic["all_articles_url"] = f"/stati/#{group}"

article_urls = {f"/{a['slug']}/" for a in video_articles}
for topic in topics:
    article_links = [
        ("video.article", topic.get("video", {}).get("article")),
        ("video.more_article", topic.get("video", {}).get("more_article")),
    ] + [
        ("faq.items[].more_article_url", item.get("more_article_url"))
        for item in topic.get("faq", {}).get("list", [])
    ]
    for field, article in article_links:
        if article and article not in article_urls:
            print(f"ПРЕДУПРЕЖДЕНИЕ в data/topics/{topic['slug']}.yaml: {field} ({article}) — "
                  f"такой статьи нет (или у неё show: false). Ссылка на статью ведёт в никуда.")

for page in practice_pages:
    for field, block in (("intro.video", page.get("intro")), ("wait_video.video", page.get("wait_video")),
                         ("warm_blanket.video", page.get("warm_blanket"))):
        article = ((block or {}).get("video") or {}).get("article")
        if article and article not in article_urls:
            print(f"ПРЕДУПРЕЖДЕНИЕ в data/topics/{page['slug']}.yaml: {field}.article ({article}) — "
                  f"такой статьи нет (или у неё show: false). Ссылка на статью ведёт в никуда.")

# Карточки на /stati/: группы в порядке data/stati-hub.yaml, внутри группы —
# от новых статей к старым; группы без статей не выводятся.
stati_hub["sections"] = []
for group in stati_hub["groups"]:
    cards = sorted((a for a in video_articles if a["topic"] == group["key"]),
                   key=lambda a: a["sort_moment"], reverse=True)
    if cards:
        stati_hub["sections"].append({"key": group["key"], "heading": group["heading"], "cards": cards})

# Данные для раздела "Материалы" на фронтенде (фильтры по меткам) и для
# строки "Лист к этому видео" в разделе "Видео" — та же схема, что у
# videos_json: один JSON-блок, который читает public/main.js.
materials_json = json.dumps(
    {
        "labelsOrder": materials_labels_order,
        "materials": [
            {
                "id": m["card_id"],
                "title": m["title"],
                "labels": m["labels"],
                "videoId": m["video_id"],
            }
            for m in materials
        ],
    },
    ensure_ascii=False,
).replace("</", "<\\/")

index_template = environment.get_template('index.html.template')
index_content = index_template.render(
    title=settings["title"],
    price=settings["price"],
    stats=settings["stats"],
    hero_stats=[hero_stat_html(t, settings["stats"]) for t in settings["hero_stats"]],
    year=today.year,
    site_url=settings["site_url"],
    favicon_v=favicon_v,
    videos_json=videos_json,
    edu_timeline=education["timeline"],
    edu_memberships=education["memberships"],
    edu_documents=education["documents"],
    edu_timeline_has_featured=education["timeline_has_featured"],
    edu_documents_visible=education["documents_visible"],
    materials=materials,
    materials_json=materials_json,
)
with open("public/index.html", mode="w", encoding="utf-8") as f:
    f.write(plain_head(index_content))

privacy_template = environment.get_template('privacy.html.template')
privacy_content = privacy_template.render(
    title=settings["title"],
    year=today.year,
    updated=ru_date(today),
    site_url=settings["site_url"],
    favicon_v=favicon_v,
)
with open("public/privacy.html", mode="w", encoding="utf-8") as f:
    f.write(plain_head(privacy_content))

# Тематические страницы (data/topics/*.yaml) — каждая в свою папку
# public/<slug>/index.html, Netlify отдаёт её по адресу /<slug>/.
topic_template = environment.get_template(TOPIC_TEMPLATE)
for topic in topics:
    topic_content = topic_template.render(
        topic=topic,
        year=today.year,
        site_url=settings["site_url"],
        favicon_v=favicon_v,
        price=settings["price"],
    )
    topic_dir = os.path.join("public", topic["slug"])
    os.makedirs(topic_dir, exist_ok=True)
    with open(os.path.join(topic_dir, "index.html"), mode="w", encoding="utf-8") as f:
        f.write(plain_head(topic_content))

# Страницы-подборки практик (data/topics/*.yaml с type: practices) —
# свой шаблон, та же схема папок public/<slug>/index.html.
practices_template = environment.get_template(PRACTICES_TEMPLATE)
for page in practice_pages:
    page_content = practices_template.render(
        topic=page,
        year=today.year,
        site_url=settings["site_url"],
        favicon_v=favicon_v,
        price=settings["price"],
    )
    page_dir = os.path.join("public", page["slug"])
    os.makedirs(page_dir, exist_ok=True)
    with open(os.path.join(page_dir, "index.html"), mode="w", encoding="utf-8") as f:
        f.write(plain_head(page_content))

# Статьи (data/video/*.yaml и data/stati/*.yaml) — public/video/<имя>/index.html
# и public/stati/<имя>/index.html, адреса /video/<имя>/ и /stati/<имя>/.
# Страницы /video/ нет; подборка всех статей — /stati/.
article_template = environment.get_template(ARTICLE_TEMPLATE)
for article in video_articles:
    article_content = article_template.render(
        topic=article,
        year=today.year,
        site_url=settings["site_url"],
        favicon_v=favicon_v,
    )
    article_dir = os.path.join("public", article["slug"])
    os.makedirs(article_dir, exist_ok=True)
    with open(os.path.join(article_dir, "index.html"), mode="w", encoding="utf-8") as f:
        f.write(plain_head(article_content))

# Папки статей, которых больше нет или у которых show: false, остаются от
# прошлой сборки — удаляем, чтобы страница не открывалась по старому адресу.
built_slugs = {a["slug"] for a in video_articles}
for prefix in ("video", "stati"):
    prefix_dir = os.path.join("public", prefix)
    if not os.path.isdir(prefix_dir):
        continue
    for name in os.listdir(prefix_dir):
        if os.path.isdir(os.path.join(prefix_dir, name)) and f"{prefix}/{name}" not in built_slugs:
            shutil.rmtree(os.path.join(prefix_dir, name))
            print(f"Удалена старая страница /{prefix}/{name}/ — статьи нет или у неё show: false.")

stati_template = environment.get_template(STATI_TEMPLATE)
stati_content = stati_template.render(
    topic=stati_hub,
    year=today.year,
    site_url=settings["site_url"],
    favicon_v=favicon_v,
)
os.makedirs(os.path.join("public", "stati"), exist_ok=True)
with open(os.path.join("public", "stati", "index.html"), mode="w", encoding="utf-8") as f:
    f.write(plain_head(stati_content))

# sitemap.xml: главная страница + PDF из раздела "Материалы" + тематические
# страницы + подборка /stati/ + статьи (без privacy — у неё noindex). Списки берутся из тех же
# data/materials.yaml и data/topics/*.yaml, что и сами разделы/страницы на
# сайте, так что сборка и sitemap не расходятся.
site_url = settings["site_url"]
sitemap_urls = (
    [f"{site_url}/"]
    + [f"{site_url}{m['url']}" for m in materials]
    + [f"{site_url}/{t['slug']}/" for t in sorted(topics + practice_pages, key=lambda t: t["slug"])]
    + [f"{site_url}/stati/"]
    + [f"{site_url}/{a['slug']}/" for a in video_articles]
)
sitemap_body = "\n".join(f"  <url><loc>{u}</loc></url>" for u in sitemap_urls)
sitemap_content = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    f"{sitemap_body}\n"
    "</urlset>\n"
)
with open("public/sitemap.xml", mode="w", encoding="utf-8") as f:
    f.write(sitemap_content)
