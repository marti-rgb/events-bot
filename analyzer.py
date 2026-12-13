# analyzer.py — v54
# v54 (2026-12-13): Parse scheduled entries, exhibition periods and metro stations.
# v53 (2026-12-08): Classify open contests and giveaways by their participation deadline.
# Earlier versions: archive/versions_history.md.
# История версий (старше двух последних) — в versions_history.md
# Переменные в GitHub → Settings → Variables:
#   ANALYZE_THINKING=0  PARSE_PAGES=1  USE_SCREEN=0  CHANNELS_PART=(пусто)

class IncompleteEventError(ValueError):
    """A model identified an event without a title or date."""

    def __init__(self, missing, date_rejected=False):
        super().__init__('Event title/date missing')
        self.missing = missing
        self.date_rejected = date_rejected


def validate_analysis(data, source_text=None, published_date=''):
    """Validate the model payload before category fitting and persistence."""
    from datetime import date
    if not isinstance(data, dict):
        raise ValueError('Model result must be an object')
    for key in ('is_event', 'is_free', 'for_children', 'has_registration', 'is_contest_or_giveaway'):
        v = data.get(key)
        if isinstance(v, str) and v.strip().lower() in ('true', 'false'):
            data[key] = v.strip().lower() == 'true'
        elif v is not None and not isinstance(v, bool):
            raise ValueError('Invalid boolean: ' + key)
    if not isinstance(data.get('is_event'), bool):
        raise ValueError('Missing is_event')
    for key in ('category_l1_arr', 'category_l2_arr', 'city_parsed'):
        v = data.get(key)
        if v is not None and (not isinstance(v, list) or any(not isinstance(x, str) for x in v)):
            raise ValueError('Invalid list: ' + key)
    for key in ('title', 'date', 'time', 'description', 'location', 'address', 'format', 'reg_link'):
        if data.get(key) is not None and not isinstance(data[key], str):
            raise ValueError('Invalid text: ' + key)
    raw_date = data.get('date')
    if data['is_event'] and source_text is not None:
        exhibition = bool(data.get('date_end') or 'выставк' in (str(data.get('title') or '') + ' ' + source_text).casefold())
        def exhibition_day(raw):
            if not raw:
                return None
            day = date.fromisoformat(raw)
            if published_date and has_explicit_calendar_day(source_text, day) and not re.search(rf'(?<!\d){day.year}(?!\d)', source_text):
                published = date.fromisoformat(published_date)
                day = day.replace(year=published.year + (day.month < published.month))
            return day
        end = exhibition_day(data['date_end']) if data.get('date_end') else None
        if end and not has_explicit_calendar_day(source_text, end):
            end = None
        data['date_end'] = end.isoformat() if end else None
        start = validate_source_date(data, source_text, published_date)
        candidate = exhibition_day(data.get('date')) if exhibition else None
        if candidate and has_explicit_calendar_day(source_text,candidate):
            start = candidate.isoformat()
        only_end = end and re.search(r'\b(?:до|по)\s+\d',source_text,re.I) and not re.search(r'\bс(?:о)?\s+\d',source_text,re.I)
        data['date_start_inferred'] = bool(only_end and published_date and (not start or start in (published_date,end.isoformat())))
        if data['date_start_inferred'] and published_date <= end.isoformat():
            start = published_date
        data['date'] = start
        if start and end and end.isoformat() < start:
            data['date_end'] = None
        data['free_dates'] = sorted({d for d in data.get('free_dates') or []
                                     if data['date_end'] and start and start <= d <= data['date_end']
                                     and has_explicit_calendar_day(source_text, date.fromisoformat(d))})
        metro = data.get('metro')
        data['metro'] = metro.strip() if isinstance(metro, str) and metro.strip().casefold() in source_text.casefold() else None
        if data.get('is_contest_or_giveaway') is None and CONTEST_CATEGORY in (data.get('category_l1_arr') or []):
            data['is_contest_or_giveaway'] = True
        if data.get('is_contest_or_giveaway') is True:
            deadline = date.fromisoformat(data['date']) if data['date'] else None
            explicitly_dated = deadline is not None and (
                data.get('relative_date') in ('today', 'tomorrow') or has_explicit_calendar_day(source_text, deadline)
            )
            if not explicitly_dated or deadline < datetime.now(timezone(timedelta(hours=3))).date():
                data['is_event'] = False
                data['date'] = None
    if data.get('date'):
        date.fromisoformat(data['date'])
    if data['is_event']:
        missing = [field for field in ('title', 'date') if not str(data.get(field) or '').strip()]
        if missing:
            raise IncompleteEventError(missing, bool(raw_date and not data.get('date')))
    return data


def validate_source_date(data, text, published_date):
    from datetime import date, timedelta

    published = date.fromisoformat(published_date) if published_date else None
    relative = data.get('relative_date')
    if relative in ('today', 'tomorrow'):
        word = 'сегодня' if relative == 'today' else 'завтра'
        if not published or not re.search(rf'\b{word}\b', text, re.IGNORECASE):
            return None
        return (published + timedelta(days=relative == 'tomorrow')).isoformat()

    value = data.get('date')
    if not value:
        return None
    event_day = date.fromisoformat(value)
    if not published or event_day.year != published.year:
        short_year = event_day.year % 100
        if not re.search(rf'(?<!\d){event_day.year}(?!\d)|'
                         rf'(?<!\d)0?{event_day.day}[./-]0?{event_day.month}[./-]{short_year:02d}(?!\d)', text):
            return None
    if event_day == published and not has_explicit_calendar_day(text, event_day):
        return None
    return event_day.isoformat()


def has_explicit_calendar_day(text, event_day):
    month_names = (r'январ\w*|jan(?:uary)?', r'феврал\w*|feb(?:ruary)?', r'март\w*|mar(?:ch)?',
                   r'апрел\w*|apr(?:il)?', r'ма[йяе]|may', r'июн\w*|jun(?:e)?', r'июл\w*|jul(?:y)?',
                   r'август\w*|aug(?:ust)?', r'сентябр\w*|sep(?:tember)?', r'октябр\w*|oct(?:ober)?',
                   r'ноябр\w*|nov(?:ember)?', r'декабр\w*|dec(?:ember)?')
    month_name = month_names[event_day.month - 1]
    day_pair = r'(?:\s*(?:[-–—,]|\bи\b|\bпо\b|\bдо\b)\s*\d{1,2})?'
    return event_day.isoformat() in text or bool(re.search(
        rf'(?<!\d)0?{event_day.day}(?:[./-]0?{event_day.month}(?!\d)|{day_pair}\s+(?:{month_name})\b)'
        rf'|\b(?:{month_name})\s+0?{event_day.day}(?!\d)',
        text, re.IGNORECASE,
    ))

import os
import re
import json
import time
import logging
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta, timezone
from database import log_parse
from openai import OpenAI

# Cerebras отключён 17.08.2026 — бесплатный доступ закрыт, требуется карта.
# Оставлено закомментированным на случай возврата.
# cerebras_client = OpenAI(
#     base_url="https://api.cerebras.ai/v1",
#     api_key=os.getenv('CEREBRAS_API_KEY')
# )

zai_client = None
if os.getenv('ZAI_API_KEY'):
    zai_client = OpenAI(
        base_url="https://api.z.ai/api/paas/v4",
        api_key=os.getenv('ZAI_API_KEY')
    )

groq_client = None
try:
    from groq import Groq
    groq_client = Groq(api_key=os.getenv('GROQ_API_KEY'))
except:
    pass

# Размышления для второй линии (analyze_post).
# Переключается переменной ANALYZE_THINKING в GitHub → Settings → Variables.
ANALYZE_THINKING = os.getenv('ANALYZE_THINKING', '0').strip().lower() in ('1', 'true', 'yes', 'on')

# Порядок обращения к моделям. Первая живая отвечает — остальные не трогаем.
SCREEN_CHAIN = [
    ('zai', zai_client, 'glm-4.5-flash'),
    ('groq', groq_client, 'openai/gpt-oss-20b'),
]

ANALYZE_CHAIN = [
    ('zai', zai_client, 'glm-4.5-flash'),
    ('groq', groq_client, 'openai/gpt-oss-120b'),
    ('groq', groq_client, 'openai/gpt-oss-20b'),
]


def _is_rate_limit(err) -> bool:
    s = str(err).lower()
    return '429' in s or 'rate limit' in s or 'too many requests' in s


def _retry_after(err, default=5.0, cap=15.0) -> float:
    """Сколько ждать перед повтором: берём из ответа сервера, если он подсказал."""
    seconds = default
    try:
        headers = getattr(getattr(err, 'response', None), 'headers', None) or {}
        raw = headers.get('retry-after') or headers.get('Retry-After')
        if raw:
            seconds = float(str(raw).strip())
    except Exception:
        seconds = default
    return max(0.5, min(seconds, cap))


def _model_attempt(attempts, model, result, **details):
    if attempts is not None:
        attempts.append({'модель': model, 'результат': result, **details})


def _record_model_error(attempts, model, error):
    if attempts is None:
        return
    details = {}
    if _is_rate_limit(error):
        now = time.time()
        headers = getattr(getattr(error, 'response', None), 'headers', {}) or {}
        delay = 0
        hint = headers.get('retry-after') or headers.get('Retry-After')
        if hint:
            try:
                delay = float(hint)
            except ValueError:
                try:
                    delay = parsedate_to_datetime(hint).timestamp() - now
                except (ValueError, TypeError, OverflowError):
                    pass
        message = str(error)
        duration = re.search(r'try again in\s+((?:\d+(?:\.\d+)?\s*[hms]\s*)+)', message, re.I)
        if duration:
            units = {'h': 3600, 'm': 60, 's': 1}
            seconds = sum(float(value) * units[unit.lower()] for value, unit in
                          re.findall(r'(\d+(?:\.\d+)?)\s*([hms])', duration[1], re.I))
            delay = max(delay, seconds)
        details['retry_at'] = now + (delay if 0 < delay < float('inf') else 60)
        limit = re.search(r'\b(tokens|requests) per (minute|day)\b', message, re.I)
        if limit:
            limits = {'tokens': 'токенов', 'requests': 'запросов', 'minute': 'в минуту', 'day': 'в сутки'}
            details['лимит'] = f'{limits[limit[1].lower()]} {limits[limit[2].lower()]}'
        for label, key in (('limit', 'порог'), ('used', 'использовано'), ('requested', 'запрошено')):
            number = re.search(rf'\b{label}\s*[:=]?\s*(\d[\d,]*)', message, re.I)
            if number:
                details[key] = int(number[1].replace(',', ''))
        _model_attempt(attempts, model, 'Лимит запросов (429)', **details)
        return
    code = getattr(error, 'status_code', None)
    _model_attempt(attempts, model, f'Ошибка HTTP {code}' if isinstance(code, int) else type(error).__name__)


def _chat(provider, client, model, prompt, max_tokens, temperature, thinking, *, retry=True):
    kwargs = dict(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        temperature=temperature,
        max_tokens=max_tokens,
    )
    if provider == 'zai':
        kwargs['extra_body'] = {"thinking": {"type": "enabled" if thinking else "disabled"}}
    sender = client if retry else client.with_options(max_retries=0)
    return sender.chat.completions.create(**kwargs)


def _strip_fence(raw: str) -> str:
    raw = (raw or '').strip()
    if raw.startswith('```'):
        raw = raw.split('```')[1]
        if raw.startswith('json'):
            raw = raw[4:]
    return raw.strip()


# ===== patch 2 (v45): fit the AI's sections (L1) to the справочник by spelling =====
# Same section written differently: case, ё/е, word order, part of the name. Words shorter than 3 letters («и») are ignored;
# words are compared by their first 5 letters («Выставка» = «Выставки», «Музыкальные» = «Музыка»).
# Exactly one candidate — taken; none or several — not guessed (patch 3 decides).
def _l1_words(s) -> set:
    s = str(s or '').lower().replace('ё', 'е')
    return {w[:5] for w in re.split(r'[^a-zа-я0-9]+', s) if len(w) >= 3}


def _match_l1(value, valid_l1: list):
    if not isinstance(value, str) or not value.strip():
        return None
    v = value.strip().lower().replace('ё', 'е')
    for c in valid_l1:
        if c.lower().replace('ё', 'е') == v:
            return c
    vw = _l1_words(value)
    if not vw:
        return None
    same = [c for c in valid_l1 if _l1_words(c) == vw]
    if len(same) == 1:
        return same[0]
    part = [c for c in valid_l1 if vw <= _l1_words(c)]
    if len(part) == 1:
        return part[0]
    return None


def _fit_l1(raw, valid_l1: list) -> tuple[list, list]:
    """Returns (sections from the справочник, values that did not fit)."""
    if not isinstance(raw, list):
        raw = [raw] if raw else []
    fitted, left = [], []
    for x in raw:
        m = _match_l1(x, valid_l1)
        if m is None:
            left.append(x)
            continue
        if m != x:
            logging.info(f"Категория подогнана: «{x}» → «{m}»")
        if m not in fitted:
            fitted.append(m)
    return fitted, left


# ===== patch 3 (v45): the AI picks the section by meaning when nothing fitted =====
PICK_L1_PROMPT = """К какому разделу относится это мероприятие? Выбери 1–2 раздела СТРОГО из списка, слово в слово.
Список разделов: {l1_list}
Если ни один раздел не подходит — верни пустой массив.

Мероприятие:
{text}

Ответь ТОЛЬКО валидным JSON без пояснений: {{"category_l1_arr": ["раздел"]}}"""


def _pick_l1(post_text: str, data: dict, valid_l1: list, attempts=None):
    """Returns a list of sections (may be empty) or None if no model answered."""
    title = str(data.get('title') or '').strip()
    desc = str(data.get('description') or '').strip()
    text = f"{title}\n{desc}".strip() if desc else f"{title}\n{(post_text or '')[:1500]}".strip()
    prompt = PICK_L1_PROMPT.format(l1_list=' / '.join(valid_l1), text=text[:2000])
    last_rate_err = None
    for attempt in (1, 2):
        rate_limited = False
        for provider, client, model in ANALYZE_CHAIN:
            if client is None:
                continue
            try:
                response = _chat(provider, client, model, prompt, max_tokens=400, temperature=0.0,
                                 thinking=False, retry=attempts is None)
                raw = _strip_fence(response.choices[0].message.content)
                if not raw:
                    _model_attempt(attempts, f'{provider}/{model}', 'Пустой ответ при подборе раздела')
                    continue
                ans = json.loads(raw)
                if isinstance(ans, dict):
                    ans = ans.get('category_l1_arr', [])
                fitted, _ = _fit_l1(ans, valid_l1)
                _model_attempt(attempts, f'{provider}/{model}', 'Подбор раздела завершён')
                return fitted[:2]
            except json.JSONDecodeError as e:
                _model_attempt(attempts, f'{provider}/{model}', 'Ошибка формата ответа при подборе раздела')
                logging.warning(f"pick_l1 JSON error {provider}/{model}: {e}")
                continue
            except Exception as e:
                _record_model_error(attempts, f'{provider}/{model}', e)
                if _is_rate_limit(e):
                    rate_limited = True
                    last_rate_err = e
                    continue
                logging.warning(f"pick_l1 error {provider}/{model}: {e}")
                continue
        if attempt == 1 and rate_limited and attempts is None:
            time.sleep(_retry_after(last_rate_err))
            continue
        break
    return None

CONTEST_CATEGORY = 'Конкурсы и розыгрыши'
CONTEST_RULES = (
    'Анонс конкурса или розыгрыша — событие, если в посте ещё предлагают принять участие и указан последний день участия или приёма заявок. '
    'Для таких анонсов этот срок считается конкретной датой, даже если отдельно дата проведения не названа. '
    'Если указан срок участия и отдельно названа дата подведения итогов, датой события считай последний день участия. '
    'Одна лишь дата итогов, вручения приза или мероприятия, билеты на которое разыгрывают, не заменяет срок участия. '
    'Посты только с итогами, списком победителей или сообщением о закрытии приёма заявок пропускай. '
    'Если конкурс или розыгрыш только упомянут внутри анонса другого мероприятия, разбирай само мероприятие.'
)

PROMPT_TEMPLATE = """Проанализируй пост из Telegram-канала. Верни ТОЛЬКО валидный JSON без markdown, без пояснений.
Дата публикации поста: {post_date}
Год этого поста: {post_year} — если в тексте события год не указан явно, используй именно {post_year} (кроме случая "неизвестен" — см. правило ниже)
Пост:
{text}
Доступные категории:
{l2_json}
JSON-структура:
{{
  "is_event": true/false,
  "is_contest_or_giveaway": true/false,
  "title": "информативное название мероприятия (минимум 5-6 слов, включая тип события). Например: 'Выставка современного искусства «Выбирай»', Не используй просто название без типа события. null если неизвестно",
  "date": "YYYY-MM-DD или null",
  "time": "HH:MM или null",
  "is_free": true/false/null,
  "price": "минимальная цена ТОЛЬКО цифрами или null",
  "has_registration": true/false,
  "reg_link": "точный URL для регистрации на это событие из ссылок поста или null",
  "for_children": true/false/null,
  "format": "offline/online/unknown",
  "location": "название места проведения или null",
  "city_parsed": ["город1", "город2"] или [],
  "address": "адрес или метро или null",
  "category_l1_arr": ["1-3 категории из: {l1_list}"],
  "category_l2_arr": ["ТОЛЬКО 1-2 наиболее точные подкатегории СТРОГО из {l2_json}. Если подходит только одна — верни одну. Не перечисляй все возможные. Пустой массив [] если нет подходящих"],
  "description": "подробное описание до 500 символов или null"
}}
Правила:
- is_event = true только если это анонс конкретного мероприятия с датой или временем
- is_event = false если пост только про скидки, распродажи, промокоды, поступление товара или новинки
- Если дата не указана явно в тексте — date = null
- is_event = false если пост содержит несколько разных мероприятий без конкретного описания одного события
- Дата публикации поста нужна ТОЛЬКО чтобы взять из неё год (см. "Год этого поста" выше), если в тексте есть день и месяц события, но нет года. НИКОГДА не используй дату публикации целиком как дату события. Если в тексте нет ни дня, ни месяца события — date = null, даже если известна дата публикации
- НИКОГДА не подставляй год по своим предположениям о текущей дате — единственный источник года по умолчанию это "Год этого поста" выше
- Если "Год этого поста" = "неизвестен" и в тексте события год явно не указан — date = null (не подставляй никакой год наугад)
- Если мероприятие идёт несколько дней или указано несколько дат ("29 и 30 августа", "с 5 по 8 сентября", "каждые выходные до 10 октября") — date = САМЫЙ РАННИЙ день из перечисленных. Никогда не подставляй вместо него дату публикации поста
- format = offline если есть адрес/место, online если zoom/трансляция/онлайн, unknown если непонятно
- for_children = true если мероприятие ТОЛЬКО для детей (утренник, детский праздник, развивашки, детский мастер-класс) или явно написано, что взрослым нельзя / только для детей
- for_children = null (семейное) ТОЛЬКО если явно сказано, что подходит и детям и взрослым ("для всей семьи", "можно с детьми", "семейный"), или это семейный формат: парк, фестиваль, квест для всей семьи
- for_children = false если явно написано, что детям нельзя (18+, "только для взрослых"), ИЛИ это лекция, концерт, вечеринка, стендап, бизнес, нетворкинг, психология, знакомства, дегустация, корпоратив и дети в посте не упоминаются
- Если сомневаешься и дети в посте не упоминаются — for_children = false
- is_free = true ТОЛЬКО если бесплатен вход или участие в самом мероприятии для всех: "бесплатно", "free", "вход свободный", "вход свободен", "0 руб", "без оплаты"
- Бесплатно С УСЛОВИЕМ — это НЕ is_free = true: "бесплатно для новых клиентов", "бесплатно первым 10", "по промокоду", "при покупке", "первое/пробное занятие бесплатно", "бесплатно для подписчиков / участников клуба / резидентов". Если цена при этом не указана — is_free = null; если указана — is_free = false и price
- Слово "бесплатно" про подарок, консультацию, разбор, диагностику, дегустацию, бонус, раздатку — не делает само мероприятие бесплатным: решай по цене входа
- is_free = false если указана цена выше нуля или ссылка в посте предлагается именно для получения билетов на описанное мероприятие. Ссылка с подписью «Билеты» или «Подробности и билеты» означает платное событие, даже без слов «купить», «оплатить» и без суммы. Явное указание на бесплатный вход или бесплатные билеты имеет приоритет. По одному домену ссылки платность не определяй.
- Если "билеты по ссылке" сопровождаются скидкой на билеты или промокодом на покупку, ставь is_free = false даже без суммы и на сайте самого организатора. Явно бесплатный вход или бесплатные билеты — is_free = true.
- Одна только "регистрация" или "запись" (ссылка, бот, телефон) без цены и без слов о бесплатности — is_free = null: у бесплатных мероприятий тоже бывает регистрация
- has_registration = true, если в посте предлагают или требуют записаться или зарегистрироваться на это событие; это отдельный признак вне зависимости от оплаты. Обычная ссылка на сайт, канал или покупку билета сама по себе не означает регистрацию.
- Для reg_link бери только точную ссылку, указанную в посте для записи на это событие. Если записываются по телефону, в личных сообщениях без ссылки или ссылка неясна, верни null.
- is_free = null если нет никаких признаков цены
- price = минимальная цена ТОЛЬКО цифрами, без слов и валюты, например "1500" (НЕ "от 1500 рублей", НЕ "1500 руб", НЕ "от 1500"). null если бесплатно или неизвестно
- location = название клуба/кафе/площадки. MAX, Telegram, WhatsApp, VK — это мессенджеры/соцсети, не место проведения, location = null
- address = улица/метро если указаны
- city_parsed = название города на русском языке (не "Moscow" — "Москва", "Мск" или "мск" — "Москва", "СПб", "Питер", "спб" — "Санкт-Петербург")
- city_parsed = массив городов проведения на русском, без районов ([] если не указан город)
- category_l1_arr и category_l2_arr — ТОЛЬКО значения из предоставленного списка
- is_event = false если пост описывает прошедшее мероприятие
- is_event = false если пост является расписанием, заголовком, афишей без конкретного описания мероприятия
- title должен быть информативным: содержать тип события (выставка, концерт, спектакль, лекция, мастер-класс и т.д.) + название. Минимум 5 слов. Не копируй заголовок поста дословно если он неинформативен

""" + CONTEST_RULES + """
Ставь is_contest_or_giveaway = true только у самостоятельного анонса конкурса или розыгрыша с открытым участием.
Для такого анонса укажи последний день участия в date и выбери раздел «Конкурсы и розыгрыши», если он есть в справочнике."""

SCREEN_PROMPT = """Определи: является ли этот пост анонсом конкретного предстоящего мероприятия с датой?

Пост:
{text}

Не является мероприятием:
- скидки, распродажи, промокоды, поступление товара и новинки без отдельного события
- прошедшие события
- расписание или афиша без описания конкретного события
- пост содержит несколько разных мероприятий без описания одного
- нет конкретной даты проведения

""" + CONTEST_RULES + """

Ответь ТОЛЬКО валидным JSON без пояснений:
{{"is_event": true}} или {{"is_event": false}}"""

async def screen_post(text: str, *, attempts=None) -> tuple[bool, str | None]:
    """Возвращает (это событие?, какая модель ответила).
    Вторым значением None — если не ответила ни одна модель."""
    if not text or len(text.strip()) < 20:
        return False, 'local/too-short'
    prompt = SCREEN_PROMPT.format(text=text[:4096]) + "\nРасписание с названиями и датами нескольких событий и выставка с датой окончания подходят."

    last_rate_err = None
    for attempt in (1, 2):
        rate_limited = False
        for provider, client, model in SCREEN_CHAIN:
            if client is None:
                continue
            try:
                response = _chat(provider, client, model, prompt, max_tokens=20,
                                 temperature=0.0, thinking=False, retry=attempts is None)
                raw = (response.choices[0].message.content or '').strip()
                if raw.startswith('```'):
                    raw = raw.split('```')[1]
                    if raw.startswith('json'):
                        raw = raw[4:]
                data = json.loads(raw.strip())
                decision = data.get('is_event') if isinstance(data, dict) else None
                if isinstance(decision, str) and decision.strip().lower() in ('true', 'false'):
                    decision = decision.strip().lower() == 'true'
                if not isinstance(decision, bool):
                    _model_attempt(attempts, f'{provider}/{model}', 'В ответе нет верного значения is_event')
                    continue
                _model_attempt(attempts, f'{provider}/{model}', 'Предварительный отбор завершён')
                return decision, f"{provider}/{model}"
            except json.JSONDecodeError as e:
                _model_attempt(attempts, f'{provider}/{model}', 'Ошибка формата предварительного ответа')
                logging.warning(f"screen_post JSON error {provider}/{model}: {e}")
                continue
            except Exception as e:
                _record_model_error(attempts, f'{provider}/{model}', e)
                if _is_rate_limit(e):
                    rate_limited = True
                    last_rate_err = e
                    logging.warning(f"screen_post rate limit {provider}/{model} — следующая модель")
                    continue
                logging.warning(f"screen_post error {provider}/{model}: {e}")
                continue

        if attempt == 1 and rate_limited and attempts is None:
            wait = _retry_after(last_rate_err)
            logging.warning(f"screen_post: все модели по лимиту, пауза {wait}s и один повтор")
            time.sleep(wait)
            continue
        break

    # Ни одна модель не ответила — пропускаем пост дальше, на вторую линию.
    return True, None


async def analyze_post(text: str, post_date: str = '', categories: dict = {}, post_links: dict | None = None,
                       *, attempts=None) -> dict | None:
    if not text or len(text.strip()) < 20:
        _model_attempt(attempts, 'local', 'В посте меньше 20 символов текста')
        return None

    l1_list = "/".join(categories.keys()) if categories else "Культура и искусство/Музыка/Кино/Театр и шоу/Выставки/Спорт и активности/Образование и лекции/Игры/Вечеринки и тусовки/Фестивали/Для детей/Знакомства/Психология и практики/Бизнес и нетворкинг/Творчество/Онлайн"
    l2_json = json.dumps(categories, ensure_ascii=False) if categories else "{}"

    post_year = post_date[:4] if post_date and len(post_date) >= 4 and post_date[:4].isdigit() else 'неизвестен'

    post_links = post_links or {}
    post_text = text[:4096]
    if post_links:
        post_text += '\n\nСсылки из поста (URL → текст ссылки):\n' + json.dumps(post_links, ensure_ascii=False)
    prompt = PROMPT_TEMPLATE.format(
        text=post_text,
        post_date=post_date,
        post_year=post_year,
        l1_list=l1_list,
        l2_json=l2_json
    )
    # This extension applies to the parser only; the admin bot has its own shared prompt copy.
    prompt += (
        '\nУточнение правил даты для этого разбора. Добавь поле "relative_date": "today", "tomorrow" или null. '
        'Если «сегодня» или «завтра» прямо относится ко времени конкретного события и конкретное число не написано, '
        'верни "today" или "tomorrow" соответственно. При известной дате публикации считай от неё. '
        'Это исключение из правила про день и месяц. При неизвестной дате публикации оставь date = null. '
        'При явно указанном дне и месяце верни relative_date = null и используй год публикации, если год события не назван. '
        '«Сегодня» о публикации, продаже билетов, начале регистрации или обновлении афиши не является датой события. '
        'Привязывай дату к названию того же события: «завтра экскурсия на выставке» — это дата экскурсии. '
        'Одно лишь расписание часов или «каждое воскресенье» — без даты. Оставь date = null.'
    )

    prompt += "\n" + 'Для расписания с несколькими названными событиями верни JSON-массив объектов в порядке поста. Для каждого нужны название и конкретная дата, допускается общий заголовок дня. Переноси только общие для пункта условия, адрес и цену. Для одного события верни обычный объект. Для непрерывной выставки верни один объект с date и date_end в YYYY-MM-DD. Если указано только «до», началом считай дату поста, если месяцы предстоящей выставки раньше месяца поста, используй следующий год. Если есть только дата открытия, date_end=null. free_dates — массив явно указанных бесплатных дат внутри периода. При платном обычном входе сохрани обычную цену и is_free=false. metro — только прямо названная станция без префикса, address — улица и дом. Для отсутствующих полей используй null или пустой массив.'
    max_tokens = 6000
    last_rate_err = None

    for attempt in (1, 2):
        rate_limited = False
        incomplete_event = None
        other_failure = False
        for provider, client, model in ANALYZE_CHAIN:
            if client is None:
                continue
            model_used = f"{provider}/{model}"
            try:
                response = _chat(provider, client, model, prompt, max_tokens=max_tokens, temperature=0.1,
                                 thinking=ANALYZE_THINKING, retry=attempts is None)
                raw = response.choices[0].message.content
                if not raw:
                    _model_attempt(attempts, model_used, 'Пустой ответ')
                    other_failure = True
                    continue
                raw = raw.strip()

                if raw.startswith('```'):
                    raw = raw.split('```')[1]
                    if raw.startswith('json'):
                        raw = raw[4:]

                data = json.loads(raw.strip())
                items = data if isinstance(data, list) else [data]
                valid = []
                for item in items:
                    if not isinstance(item, dict):
                        raise ValueError('Invalid event object')
                    if len(items) > 1 and not (item.get('title') and item.get('date')):
                        continue
                    try:
                        data = validate_analysis(item, text[:4096], post_date)
                    except IncompleteEventError:
                        if len(items) == 1:
                            raise
                        continue
                    reg_link = (data.get('reg_link') or '').strip()
                    data['reg_link'] = reg_link if reg_link in post_links else None
                    if data['reg_link'] is None and len(items) == 1:
                        candidates = [url for url, label in post_links.items() if label.strip().casefold() == 'регистрация']
                        if len(candidates) == 1:
                            data['reg_link'] = candidates[0]
                    data['has_registration'] = data.get('has_registration') is True or data['reg_link'] is not None
                    if data and isinstance(data.get('category_l2_arr'), list):
                        data['category_l2_arr'] = [x.lower() for x in data['category_l2_arr']]
                    if data and categories:
                        valid_l2 = [l2.lower() for l1_vals in categories.values() for l2 in l1_vals]
                        data['category_l2_arr'] = [x for x in (data.get('category_l2_arr') or []) if x in valid_l2]
                    if data and categories:
                        # patch 2, 3 (v45): fit to the справочник; nothing fitted for an event -> the AI picks by meaning
                        valid_l1 = list(categories.keys())
                        if data['is_event'] and data.get('is_contest_or_giveaway') is True and CONTEST_CATEGORY in categories:
                            data['category_l1_arr'] = [CONTEST_CATEGORY]
                            data['category_l2_arr'] = []
                        fitted, left = _fit_l1(data.get('category_l1_arr'), valid_l1)
                        data['category_l1_arr'] = fitted
                        if not fitted and data.get('is_event'):
                            picked = _pick_l1(data.get("description") or data.get("title") or text, data, valid_l1, attempts)
                            if picked is None:
                                _model_attempt(attempts, model_used, 'Нет подтверждённого раздела справочника')
                                logging.warning(f"{model_used}: категория {left} не из справочника, повторный запрос не ответил — пост повторится в следующем прогоне")
                                return None
                            data['category_l1_arr'] = picked
                            logging.info(f"Категория выбрана повторным запросом: {left} → {picked}")
                    if data and not data.get('category_l1_arr'):
                        data['is_event'] = False
                    if data:
                        data['model'] = model_used
                    if data.get('is_event'):
                        valid.append(data)
                data = dict(valid[0]) if valid else {'is_event': False, 'model': model_used}
                if len(items) > 1 and valid:
                    data['events'] = valid
                _model_attempt(attempts, model_used, 'Ответ прошёл проверку')
                logging.info(f"{model_used}: {data}")
                return data

            except json.JSONDecodeError as e:
                _model_attempt(attempts, model_used, 'Ошибка формата ответа')
                other_failure = True
                logging.warning(f"JSON parse error {model_used}: {e}")
                continue
            except Exception as e:
                if isinstance(e, IncompleteEventError):
                    incomplete_event = e
                    fields = {'title': 'название', 'date': 'дата'}
                    _model_attempt(attempts, model_used, 'Не хватает данных для карточки',
                                   **{'поля': [fields[field] for field in e.missing],
                                      'дата не подтверждена текстом': e.date_rejected,
                                      'дата публикации': post_date or None})
                    logging.warning(f"{model_used}: {e}")
                elif _is_rate_limit(e):
                    _record_model_error(attempts, model_used, e)
                    other_failure = True
                    rate_limited = True
                    last_rate_err = e
                    logging.warning(f"rate limit {model_used} — следующая модель")
                    continue
                else:
                    _record_model_error(attempts, model_used, e)
                    other_failure = True
                    logging.error(f"API error {model_used}: {e}")
                if attempts is not None:
                    continue
                log_parse(
                    channel='',
                    post_id='',
                    model=model_used,
                    fallback=provider != 'zai',
                    success=False,
                    error=str(e)[:500]
                )
                continue

        if attempt == 1 and rate_limited and attempts is None:
            wait = _retry_after(last_rate_err)
            logging.warning(f"analyze_post: все модели по лимиту, пауза {wait}s и один повтор")
            time.sleep(wait)
            continue
        break

    if last_rate_err is not None and attempts is None:
        log_parse(
            channel='',
            post_id='',
            model='all',
            fallback=True,
            success=False,
            error=f"rate limit на всех моделях: {str(last_rate_err)[:400]}"
        )
    if incomplete_event is not None and not other_failure:
        raise incomplete_event
    return None
