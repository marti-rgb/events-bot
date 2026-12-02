# sheets_config.py — v5
# v5 (2026-12-02): Require an explicit channel status and distinguish an unreadable stop-tag sheet.
# v4 (2026-11-20): Recognize the city column at index zero.
# Earlier versions: archive/versions_history.md.
import os
import httpx
import logging
import csv
import io

SPREADSHEET_ID = os.getenv('SHEET_ID', '')

def get_sheet_csv(sheet_name: str) -> list[list[str]]:
    # headers=1: exactly one header row. Without it Google guesses and may glue the first data row into the header
    # (happened 03.10.2026 after new columns in «Каналы»: header became 'channel leelanr' -> 0 channels parsed)
    url = f'https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}/gviz/tq?tqx=out:csv&headers=1&sheet={sheet_name}'
    response = httpx.get(url, timeout=15)
    response.raise_for_status()
    reader = csv.reader(io.StringIO(response.text))
    return [row for row in reader]

def load_channels() -> list[dict]:
    try:
        rows = get_sheet_csv('Каналы')
        if not rows:
            return []
        header = [h.lower() for h in rows[0]]
        # logging.info(f"Заголовки листа Каналы: {header}")
        channel_idx = header.index('channel')
        city_idx = header.index('город') if 'город' in header else None
        status_idx = header.index('статус')
        
        channels = []
        for row in rows[1:]:
            if len(row) <= channel_idx:
                continue
            channel = row[channel_idx].strip()
            if not channel:
                continue
            city = (row[city_idx].strip() if city_idx is not None and len(row) > city_idx else '') or 'Москва'
            status = row[status_idx].strip().lower() if len(row) > status_idx else ''
            if status != 'активный':
                continue
            channels.append({
                'channel': channel,
                'city': city,
                'threads': None,
                'exclude_threads': [],
            })
        logging.info(f"Загружено каналов: {len(channels)}")
        return channels
    except Exception as e:
        logging.error(f"Ошибка загрузки каналов: {e}")
        return []

def load_keywords() -> list[str]:
    try:
        rows = get_sheet_csv('Ключевые слова')
        if not rows:
            return []
        keywords = [row[0].strip() for row in rows[1:] if row and row[0].strip()]
        logging.info(f"Загружено ключевых слов: {len(keywords)}")
        return keywords
    except Exception as e:
        logging.error(f"Ошибка загрузки ключевых слов: {e}")
        return []

UNAVAILABLE_CHANNELS = []

# patch 1 (v3): last-resort list of sections (L1) when neither the Google sheet nor categories_catalog answered.
# No subcategories here — in this mode L2 is not kept. If the sheet «Категории» changes, update this list too.
CATEGORIES_FALLBACK = {
    'Культура и искусство': [], 'Музыка': [], 'Кино': [], 'Театр и шоу': [],
    'Выставки': [], 'Спорт и активности': [], 'Образование и лекции': [],
    'Игры': [], 'Вечеринки и тусовки': [], 'Фестивали': [], 'Для детей': [],
    'Знакомства': [], 'Психология и практики': [], 'Бизнес и нетворкинг': [],
    'Творчество': [], 'Онлайн': [],
}

def load_categories() -> dict:
    try:
        rows = get_sheet_csv('Категории')
        if not rows:
            return {}
        header = [h.lower() for h in rows[0]]
        l1_idx = header.index('category_l1')
        l2_idx = header.index('category_l2')
        
        categories = {}
        for row in rows[1:]:
            if len(row) <= max(l1_idx, l2_idx):
                continue
            l1 = row[l1_idx].strip()
            l2 = row[l2_idx].strip()
            if not l1:
                continue
            if l1 not in categories:
                categories[l1] = []
            if l2:
                categories[l1].append(l2)
        
        logging.info(f"Загружено категорий l1: {len(categories)}")
        return categories
    except Exception as e:
        logging.error(f"Ошибка загрузки категорий: {e}")
        return {}

def match_category_l2(groq_l2: str, categories: dict, l1: str) -> str:
    if not groq_l2 or not l1 or l1 not in categories:
        return groq_l2 or 'другое'
    groq_lower = groq_l2.lower().strip()
    for l2 in categories[l1]:
        if l2.lower() in groq_lower or groq_lower in l2.lower():
            return l2
    return groq_l2

def load_stop_tags() -> list[str] | None:
    try:
        rows = get_sheet_csv('Стоп-теги')
        heading = rows[0][0].strip() if rows and rows[0] else ''
        if not heading or heading.startswith(('<', '/*', 'google.visualization.')):
            logging.error('Стоп-теги: лист не содержит заголовка')
            return None
        tags = [row[0].strip().lower() for row in rows[1:] if row and row[0].strip()]
        logging.info(f"Загружено стоп-тегов: {len(tags)}")
        return tags
    except Exception as e:
        logging.error(f"Ошибка загрузки стоп-тегов: {e}")
        return None
