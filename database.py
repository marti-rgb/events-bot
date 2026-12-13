# database.py — v17
# v17 (2026-12-13): Store schedule items, periods and stations.
# v16 (2026-12-13): Approve queued duplicate groups in all-groups mode and count committed decisions.
# Earlier versions: archive/versions_history.md.
import os
import json
import logging
import re
import psycopg2
from psycopg2.extras import RealDictCursor

DATABASE_URL = os.getenv('DATABASE_URL')

def get_conn():
    return psycopg2.connect(
        host="aws-1-eu-central-1.pooler.supabase.com",
        port=5432,
        dbname="postgres",
        user="postgres.phkwivzwzcowgnpnlxre",
        password=os.environ.get("DB_PASSWORD"),
        cursor_factory=RealDictCursor,
        connect_timeout=10
    )
def init_db():
    conn = get_conn()
    c = conn.cursor()
    
    c.execute('''
        CREATE TABLE IF NOT EXISTS events (
            id SERIAL PRIMARY KEY,
            title TEXT NOT NULL,
            date TEXT,
            time TEXT,
            is_free BOOLEAN,
            for_children BOOLEAN,
            format TEXT,
            category TEXT,
            description TEXT,
            source_url TEXT UNIQUE,
            channel TEXT,
            city TEXT DEFAULT 'Москва',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    c.execute('''
        CREATE TABLE IF NOT EXISTS processed_posts (
            id SERIAL PRIMARY KEY,
            channel TEXT,
            message_id INTEGER,
            processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(channel, message_id)
        )
    ''')
    
    conn.commit()
    conn.close()
    logging.info("БД инициализирована")

def is_post_processed(channel: str, message_id: int) -> bool:
    conn = get_conn()
    c = conn.cursor()
    c.execute('SELECT 1 FROM processed_posts WHERE channel=%s AND message_id=%s', (channel, message_id))
    result = c.fetchone()
    conn.close()
    return result is not None

def mark_post_processed(channel: str, message_id: int):
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute('INSERT INTO processed_posts (channel, message_id) VALUES (%s, %s) ON CONFLICT DO NOTHING', (channel, message_id))
        conn.commit()
    except Exception as e:
        logging.error(f"mark_post_processed error: {e}")
        raise
    finally:
        conn.close()

def _session_times(value):
    """Normalize single times and lists already saved by the parser."""
    if not value:
        return set()
    parts = re.split(r',\s*', value.strip())
    if not all(re.fullmatch(r'(?:[01]?\d|2[0-3]):[0-5]\d', part) for part in parts):
        return set()
    return {part.zfill(5) for part in parts}


def _merge_exact_event(cur, event, city):
    title, day, place = event.get('title'), event.get('date'), event.get('location')
    if not title or not day or not city or not place or not place.strip():
        return False

    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))", (title, day))
    cur.execute("""
        SELECT id, time, added_by_user FROM events WHERE title=%s AND date=%s AND date_end IS NULL
        AND lower(btrim(COALESCE(NULLIF(city_parsed->>0, ''), city))) = lower(btrim(%s))
        AND lower(btrim(location)) = lower(btrim(%s))
        AND (COALESCE(is_ignored, false) = false OR ignored_reason = 'queue')
        ORDER BY (added_by_user IS NULL) DESC, id LIMIT 1 FOR UPDATE
    """, (title, day, city, place))
    row = cur.fetchone()
    if not row:
        return False

    incoming = _session_times(event.get('time'))
    old = _session_times(row['time'])
    if row['added_by_user'] is None and incoming - old and (old or not row['time']):
        cur.execute('UPDATE events SET time = %s WHERE id = %s',
                    (', '.join(sorted(old | incoming)), row['id']))
    return True


def _merge_exhibition(cur, event, city):
    if not all((event.get('date_end'), event.get('location'), city, event.get('title'))):
        return False
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (event['title'].casefold(), city.casefold()))
    cur.execute("""SELECT id FROM events WHERE lower(title)=lower(%s) AND lower(location)=lower(%s)
                AND lower(coalesce(nullif(city_parsed->>0,''),city))=lower(%s)
                AND added_by_user IS NULL AND NOT coalesce(is_ignored,false)
                AND date_end >= %s AND date <= %s AND (date=%s OR date_end=%s)
                AND split_part(coalesce(source_url,''),'#',1) <> split_part(%s,'#',1) ORDER BY id LIMIT 2 FOR UPDATE""",
                (event['title'], event['location'], city, event['date'], event['date_end'],
                 event['date'], event['date_end'], event['source_url']))
    rows = cur.fetchall()
    if len(rows) != 1:
        return False
    cur.execute("""UPDATE events SET date=CASE WHEN date_start_inferred AND NOT %s THEN %s
                WHEN NOT date_start_inferred AND %s THEN date ELSE least(date,%s) END,
                date_start_inferred=date_start_inferred AND %s, date_end=%s,
                free_dates=ARRAY(SELECT DISTINCT d FROM unnest(free_dates || %s::text[]) d WHERE d <= %s),
                price=coalesce(%s,price), is_free=coalesce(%s,is_free) WHERE id=%s""",
                (bool(event.get('date_start_inferred')), event['date'], bool(event.get('date_start_inferred')), event['date'],
                 bool(event.get('date_start_inferred')), event['date_end'], event['free_dates'], event['date_end'],
                 event.get('price'), event.get('is_free'), rows[0]['id']))
    return True


def _store_event(c, event):
    event = dict(event)
    city = (event.get('city_parsed') or [None])[0] or event.get('city')
    # A retry after saving the original source cannot apply its data to another card.
    c.execute("""
        SELECT 1 FROM events WHERE source_url = %s
          AND ignored_reason IS DISTINCT FROM 'manual'
    """, (event.get('source_url'),))
    if c.fetchone():
        return None
    if _merge_exhibition(c, event, city) or ('#event-' not in event['source_url']
            and not event.get('date_end') and _merge_exact_event(c, event, city)):
        return None
    logging.info(f"categories before save: {event.get('category_l1_arr')} / {event.get('category_l2_arr')}")
    logging.info(f"saving arr: {event.get('category_l1_arr')} / {event.get('category_l2_arr')}")
    event['category_l1_arr'] = json.dumps(event.get('category_l1_arr', []), ensure_ascii=False)
    event['category_l2_arr'] = json.dumps(event.get('category_l2_arr', []), ensure_ascii=False)
    event['city_parsed'] = json.dumps(event.get('city_parsed', []), ensure_ascii=False)
    event.setdefault('date_start_inferred', False)
    event.setdefault('metro', None)
    event.setdefault('date_end', None)
    event.setdefault('free_dates', [])
    event.setdefault('has_registration', False)
    event.setdefault('reg_link', None)
    c.execute('''
        INSERT INTO events (title, date, time, is_free, for_children, format, category_l1_arr, category_l2_arr,
                            description, location, address, price, source_url, channel, city, model, city_parsed,
                            has_registration, reg_link, metro, date_end, free_dates, date_start_inferred)
        VALUES (%(title)s, %(date)s, %(time)s, %(is_free)s, %(for_children)s, %(format)s, %(category_l1_arr)s, %(category_l2_arr)s,
                %(description)s, %(location)s, %(address)s, %(price)s, %(source_url)s, %(channel)s, %(city)s, %(model)s,
                %(city_parsed)s, %(has_registration)s, %(reg_link)s, %(metro)s, %(date_end)s, %(free_dates)s, %(date_start_inferred)s)
        ON CONFLICT (source_url) WHERE ignored_reason IS DISTINCT FROM 'manual' DO NOTHING
        RETURNING id
    ''', event)
    row = c.fetchone()
    new_id = row['id'] if row else None
    if row and not event.get('date_end') and event.get('description') and city and str(event.get('location') or '').strip():
        c.execute('''
            SELECT id FROM events 
            WHERE date = %s AND date_end IS NULL
            AND description IS NOT NULL
            AND similarity(description, %s) > 0.95
            AND lower(btrim(COALESCE(NULLIF(city_parsed->>0, ''), city))) = lower(btrim(%s))
            AND lower(btrim(location)) = lower(btrim(%s))
            AND EXISTS (SELECT 1 FROM bot_settings WHERE key='dup_auto' AND lower(value) IN ('on','true','1','yes','all'))
            AND id != %s AND split_part(source_url, '#', 1) <> split_part(%s, '#', 1)
            AND (COALESCE(is_ignored, false) = false OR ignored_reason = 'queue')
            LIMIT 1
        ''', (event.get('date'), event.get('description'), city, event.get('location'), new_id, event.get('source_url')))
        duplicate = c.fetchone()
        if duplicate:
            c.execute('''
                UPDATE events SET is_ignored = true, ignored_reason = 'duplicate'
                WHERE id = %s
            ''', (new_id,))
            logging.info(f"Дубликат помечен: id={new_id}, оригинал id={duplicate['id']}")
            new_id = None  # already hidden by the old 0.95 check — nothing for dedup.py to do
    return new_id


def save_post_events(channel, message_id, events):
    """Save all items and the completion marker in the same transaction."""
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("""INSERT INTO processed_posts (channel,message_id) VALUES (%s,%s)
                    ON CONFLICT DO NOTHING RETURNING message_id""", (channel, message_id))
        if not cur.fetchone():
            conn.rollback()
            return []
        rows = [(_store_event(cur, event), event) for event in events]
        conn.commit()
        return rows
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def save_event(event):
    conn = get_conn()
    try:
        row = _store_event(conn.cursor(), event)
        conn.commit()
        return row
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def log_parse(channel: str, post_id: str, model: str, fallback: bool, success: bool, error: str = None, category_l1_arr: list = [], category_l2_arr: list = [], stage: str = 'analyze', qualified=None, metrics_version=0):
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute('''
            INSERT INTO parse_logs (channel, post_id, model, fallback, success, error, category_l1_arr, category_l2_arr, stage, qualified, metrics_version)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ''', (channel, post_id, model, fallback, success, error,
              json.dumps(category_l1_arr, ensure_ascii=False),
              json.dumps(category_l2_arr, ensure_ascii=False),
              stage, qualified, metrics_version))
        conn.commit()
    except Exception as e:
        logging.error(f"log_parse error: {e}")
        if metrics_version:
            raise
    finally:
        conn.close()

# ===== patch 1 (v3): copy of the sheet «Категории» in the database =====
# The parser reads the sheet first; on success it overwrites categories_catalog, so the copy is always fresh.
# If the sheet did not answer, the parser reads this copy. The bots' catalog (get_categories_l1) is limited to it.
CATALOG_MIN_SECTIONS = 5  # a sheet read with fewer sections is treated as broken and does not overwrite the copy

def load_categories_db() -> dict:
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"load_categories_db connect error: {e}")
        return {}
    c = conn.cursor()
    try:
        c.execute('SELECT category_l1, category_l2 FROM categories_catalog ORDER BY id')
        cats = {}
        for row in c.fetchall():
            l1 = (row['category_l1'] or '').strip()
            l2 = (row['category_l2'] or '').strip()
            if not l1:
                continue
            cats.setdefault(l1, [])
            if l2 and l2 not in cats[l1]:
                cats[l1].append(l2)
        logging.info(f"Справочник из базы: разделов {len(cats)}")
        return cats
    except Exception as e:
        logging.error(f"load_categories_db error: {e}")
        return {}
    finally:
        conn.close()

def save_categories_db(categories: dict):
    """Returns True (saved), False (database error) or None (not saved: the sheet looks broken)."""
    if not categories or len(categories) < CATALOG_MIN_SECTIONS:
        logging.warning(f"save_categories_db: в листе всего {len(categories or {})} разделов — копию в базе не перезаписываю")
        return None
    rows = []
    for l1, l2_list in categories.items():
        for l2 in (l2_list or ['']):
            rows.append((len(rows) + 1, l1, l2 or ''))
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"save_categories_db connect error: {e}")
        return False
    c = conn.cursor()
    try:
        c.execute('LOCK TABLE categories_catalog IN EXCLUSIVE MODE')  # parallel parser parts wait for each other
        c.execute('DELETE FROM categories_catalog')
        c.executemany(
            'INSERT INTO categories_catalog (id, category_l1, category_l2) VALUES (%s, %s, %s)',
            rows)
        conn.commit()
        logging.info(f"Копия справочника в базе обновлена: разделов {len(categories)}, строк {len(rows)}")
        return True
    except Exception as e:
        conn.rollback()
        logging.error(f"save_categories_db error: {e}")
        return False
    finally:
        conn.close()

def log_rejected_post(channel: str, post_id: str, text: str):
    """Сохраняет текст поста, который нейросеть сочла НЕ событием —
    для последующего поиска новых стоп-слов частотным анализом.
    Никак не влияет на сохранение событий, только на этот побочный лог."""
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute('''
            INSERT INTO rejected_posts (channel, post_id, text)
            VALUES (%s, %s, %s)
        ''', (channel, post_id, (text or '')[:2000]))
        conn.commit()
    except Exception as e:
        logging.error(f"log_rejected_post error: {e}")
    finally:
        conn.close()

def start_parse_session(github_run_id: str = None, github_run_url: str = None) -> int:
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute('''
            INSERT INTO parse_sessions (github_run_id, github_run_url)
            VALUES (%s, %s) RETURNING id
        ''', (github_run_id, github_run_url))
        session_id = c.fetchone()['id']
        conn.commit()
        return session_id
    except Exception as e:
        logging.error(f"start_parse_session error: {e}")
        return None
    finally:
        conn.close()

def finish_parse_session(session_id: int, stats: dict):
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute('SELECT COUNT(*) as cnt FROM events', )
        total = c.fetchone()['cnt']
        c.execute('''
            UPDATE parse_sessions SET
                session_end = now(),
                posts_fetched = %s,
                posts_processed = %s,
                posts_saved = %s,
                posts_skipped = %s,
                posts_error = %s,
                channels_processed = %s,
                total_events_in_db = %s
            WHERE id = %s
        ''', (
            stats.get('fetched', 0),
            stats.get('processed', 0),
            stats.get('saved', 0),
            stats.get('skipped', 0),
            stats.get('error', 0),
            stats.get('channels', 0),
            total,
            session_id
        ))
        conn.commit()
    except Exception as e:
        logging.error(f"finish_parse_session error: {e}")
    finally:
        conn.close()

def has_session_today() -> bool:
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute('''
            SELECT COUNT(*) as cnt FROM parse_sessions
            WHERE session_start::date = CURRENT_DATE
        ''')
        return c.fetchone()['cnt'] > 0
    except Exception as e:
        logging.error(f"has_session_today error: {e}")
        return False
    finally:
        conn.close()


# ===== v5: semantic duplicates (task 56). The brain lives in dedup.py, the SQL lives here. =====
# Tables and settings come from migration_20261021_dup.sql:
#   event_vectors (event_id, vec, model, built_at)
#   dup_groups (id, day, city, keep_id, status, decided_at, created_at)
#   dup_group_items (group_id, event_id, score, by_ai, reason, hidden)
#   bot_settings: dup_hi, dup_lo, dup_auto, dup_ai_budget

DUP_DEFAULTS = {'dup_hi': 0.93, 'dup_lo': 0.80, 'dup_auto': 'off', 'dup_ai_budget': 50,
                'dup_old_ai_budget': 100}

# The same «today» the add-bot and cleanup_event_vectors() use: events.date is text 'YYYY-MM-DD', Moscow time.
_TODAY_MSK = "to_char(now() AT TIME ZONE 'Europe/Moscow', 'YYYY-MM-DD')"


def get_dup_settings() -> dict:
    """Thresholds and switches, read once per run. Any missing or broken value falls back to the default."""
    out = {'hi': DUP_DEFAULTS['dup_hi'], 'lo': DUP_DEFAULTS['dup_lo'],
           'auto': False, 'ai_budget': DUP_DEFAULTS['dup_ai_budget'],
           'old_ai_budget': DUP_DEFAULTS['dup_old_ai_budget']}
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"get_dup_settings connect error: {e}")
        return out
    c = conn.cursor()
    try:
        c.execute("SELECT key, value FROM bot_settings WHERE key LIKE 'dup\\_%'")
        raw = {row['key']: (row['value'] or '').strip() for row in c.fetchall()}
        try:
            out['hi'] = float(raw.get('dup_hi', DUP_DEFAULTS['dup_hi']))
        except ValueError:
            pass
        try:
            out['lo'] = float(raw.get('dup_lo', DUP_DEFAULTS['dup_lo']))
        except ValueError:
            pass
        try:
            out['ai_budget'] = max(0, int(raw.get('dup_ai_budget', DUP_DEFAULTS['dup_ai_budget'])))
        except ValueError:
            pass
        try:
            out['old_ai_budget'] = max(0, int(raw.get('dup_old_ai_budget', DUP_DEFAULTS['dup_old_ai_budget'])))
        except ValueError:
            pass
        auto_mode = raw.get('dup_auto', 'off').lower()
        out['auto'] = auto_mode in ('1', 'on', 'true', 'yes')
        out['auto_all'] = auto_mode == 'all'
        if out['lo'] > out['hi']:
            out['lo'] = out['hi']
        return out
    except Exception as e:
        logging.error(f"get_dup_settings error: {e}")
        return out
    finally:
        conn.close()


def _vec_literal(vec) -> str:
    return '[' + ','.join(f"{float(x):.6f}" for x in vec) + ']'


def save_event_vector(event_id: int, vec, model: str) -> bool:
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"save_event_vector connect error: {e}")
        return False
    c = conn.cursor()
    try:
        c.execute('''
            INSERT INTO event_vectors (event_id, vec, model)
            VALUES (%s, %s::vector, %s)
            ON CONFLICT (event_id) DO UPDATE SET vec = excluded.vec, model = excluded.model, built_at = now()
        ''', (event_id, _vec_literal(vec), model))
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logging.error(f"save_event_vector error (event {event_id}): {e}")
        return False
    finally:
        conn.close()


def save_event_vectors_bulk(rows: list, model: str) -> int:
    """v6: many vectors in one connection — the old-events check builds hundreds at once.
    rows = [(event_id, vec), …]. Returns how many were saved (0 on any failure: the caller just skips them)."""
    if not rows:
        return 0
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"save_event_vectors_bulk connect error: {e}")
        return 0
    c = conn.cursor()
    try:
        c.executemany('''
            INSERT INTO event_vectors (event_id, vec, model)
            VALUES (%s, %s::vector, %s)
            ON CONFLICT (event_id) DO UPDATE SET vec = excluded.vec, model = excluded.model, built_at = now()
        ''', [(eid, _vec_literal(vec), model) for eid, vec in rows])
        conn.commit()
        return len(rows)
    except Exception as e:
        conn.rollback()
        logging.error(f"save_event_vectors_bulk error: {e}")
        return 0
    finally:
        conn.close()


def event_city(event_id: int):
    """City the way search understands it: what the AI found in the post, otherwise the channel's city."""
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"event_city connect error: {e}")
        return None
    c = conn.cursor()
    try:
        c.execute("""
            SELECT COALESCE(NULLIF(city_parsed->>0, ''), NULLIF(city, '')) AS city
            FROM events WHERE id = %s
        """, (event_id,))
        row = c.fetchone()
        return row['city'] if row else None
    except Exception as e:
        logging.error(f"event_city error: {e}")
        return None
    finally:
        conn.close()


def find_events_without_vector(day: str, city, limit: int) -> list:
    """Events of the same day and city that have no vector yet — the backfill of what was already in the base."""
    if limit <= 0:
        return []
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"find_events_without_vector connect error: {e}")
        return []
    c = conn.cursor()
    try:
        c.execute("""
            SELECT e.id, e.title, e.location, e.address, e.description
            FROM events e
            LEFT JOIN event_vectors v ON v.event_id = e.id
            WHERE v.event_id IS NULL
              AND e.date = %s
              AND COALESCE(NULLIF(e.city_parsed->>0, ''), NULLIF(e.city, '')) IS NOT DISTINCT FROM %s
              AND (COALESCE(e.is_ignored, false) = false OR e.ignored_reason = 'queue')
            ORDER BY e.id DESC
            LIMIT %s
        """, (day, city, limit))
        return [dict(row) for row in c.fetchall()]
    except Exception as e:
        logging.error(f"find_events_without_vector error: {e}")
        return []
    finally:
        conn.close()


def _dup_text_key(column: str) -> str:
    # Columns below are fixed SQL expressions, never user input.
    return f"trim(regexp_replace(replace(lower(COALESCE({column}, '')), 'ё', 'е'), '[^a-zа-я0-9]+', ' ', 'g'))"


def _dup_title_terms(column: str) -> str:
    # Short stems tolerate Russian endings; generic advertising words are not event names.
    stops = "'беспл','посещ','вход','визит','мероп','событ','фести','выста','конце','спект','прогр','рамка','акция','акции','москв','моско','город','сегод','пригл','билет'"
    return f"""ARRAY(SELECT DISTINCT left(word, 5)
        FROM unnest(string_to_array({_dup_text_key(column)}, ' ')) AS t(word)
        WHERE length(word) >= 4 AND left(word, 5) NOT IN ({stops})
        ORDER BY 1)"""


def _dup_registration_key(column: str) -> str:
    # Keep the host and a route to one event. Tracking on Timepad cannot change its event ID.
    return f"""CASE WHEN {column} ~* '^https?://[a-z0-9.-]+[.]timepad[.]ru/event/[0-9]+([/?#]|$)'
        THEN substring(lower({column}) from '^https?://([a-z0-9.-]+[.]timepad[.]ru/event/[0-9]+)')
        WHEN {column} ~* '^https?://[a-z0-9.-]+/(event|events)/[^/?#]+'
        THEN rtrim(regexp_replace(split_part({column}, '#', 1), '^https?://', '', 'i'), '/')
        ELSE NULL END"""


def _dup_name_words(column: str) -> str:
    generic = "'бесплатно','бесплатный','бесплатная','мероприятие','мероприятий','фестиваль','выставка','экскурсия','спектакль','регистрация','современный','современная','исторический','посвященный','новогодний','коллекция','программа'"
    return f"""ARRAY(SELECT DISTINCT word FROM unnest(string_to_array({_dup_text_key(column)}, ' ')) AS t(word)
        WHERE length(word) >= 8 AND word NOT IN ({generic}) AND word ~ '[a-zа-я]')"""


def find_dup_candidates(event_id: int, limit: int, min_score: float,
                        only_checked: bool = False, supplemental: bool = False):
    """Nearest events by meaning inside the same day and city.
    Skipped: other time (unless one of the two has none), rows of the same post, pairs that already share a
    group (waiting, decided, «не дубли» or taken out by the admin — v6: any group, so no pair is judged twice),
    and everything hidden from search.
    only_checked (v6, old-events check): only neighbours already checked for duplicates. Two unchecked events
    meet once — when the second of them is checked, the first one is already marked."""
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"find_dup_candidates connect error: {e}")
        return None
    c = conn.cursor()
    try:
        c.execute(f"""
            WITH me AS (
                SELECT e.id,
                       e.date, e.date_end,
                       COALESCE(NULLIF(e.city_parsed->>0, ''), NULLIF(e.city, '')) AS city,
                       NULLIF(e.time, '') AS tm,
                       split_part(COALESCE(e.source_url, ''), '#', 1) AS post_url,
                       v.vec AS vec, v.model AS vector_model,
                       {_dup_text_key('e.location')} AS place_key,
                       {_dup_registration_key('e.reg_link')} AS registration_key,
                       {_dup_name_words('e.title')} AS name_words,
                       {_dup_text_key('e.title')} AS title_key,
                       {_dup_title_terms('e.title')} AS title_terms
                FROM events e
                LEFT JOIN event_vectors v ON v.event_id = e.id
                WHERE e.id = %s
                  AND (COALESCE(e.is_ignored, false) = false OR e.ignored_reason = 'queue')
            ),
            -- v7: every start time on my side — mine and those of my waiting groups (excluded rows don't count)
            my_times AS (
                SELECT me.tm AS t FROM me
                UNION
                SELECT NULLIF(ek.time, '')
                FROM me
                JOIN dup_group_items mi ON mi.event_id = me.id AND COALESCE(mi.reason, '') <> 'excluded'
                JOIN dup_groups mg ON mg.id = mi.group_id AND mg.status = 'wait'
                JOIN dup_group_items mj ON mj.group_id = mi.group_id AND COALESCE(mj.reason, '') <> 'excluded'
                JOIN events ek ON ek.id = mj.event_id
            ), my_members AS (
                SELECT me.id FROM me
                UNION
                SELECT mj.event_id FROM me
                JOIN dup_group_items mi ON mi.event_id = me.id AND COALESCE(mi.reason, '') <> 'excluded'
                JOIN dup_groups mg ON mg.id = mi.group_id AND mg.status = 'wait'
                JOIN dup_group_items mj ON mj.group_id = mi.group_id AND COALESCE(mj.reason, '') <> 'excluded'
            ), eligible AS (
            SELECT e.id, e.title, e.date, e.time, e.location, e.address, e.price, e.description,
                   CASE WHEN v.model = me.vector_model THEN 1 - (v.vec <=> me.vec) END AS score,
                   (length(me.place_key) >= 6
                    AND me.place_key <> {_dup_text_key('me.city')}
                    AND me.place_key NOT IN ('онлайн', 'online', 'весь город')
                    AND {_dup_text_key('e.location')} = me.place_key) AS same_place,
                   me.city AS candidate_city,
                   me.tm AS my_time,
                   me.registration_key AS my_registration,
                   {_dup_registration_key('e.reg_link')} AS registration_key,
                   ARRAY(SELECT unnest(me.name_words) INTERSECT SELECT unnest({_dup_name_words('e.title')})
                         EXCEPT SELECT unnest({_dup_name_words('e.location')})) AS shared_names,
                   me.title_key AS my_title_key, me.title_terms AS my_title_terms,
                   {_dup_text_key('e.title')} AS title_key,
                   {_dup_title_terms('e.title')} AS title_terms
            FROM events e
             LEFT JOIN event_vectors v ON v.event_id = e.id
            CROSS JOIN me
            WHERE e.id <> me.id
              AND e.date = me.date AND me.date_end IS NULL AND e.date_end IS NULL
              AND COALESCE(NULLIF(e.city_parsed->>0, ''), NULLIF(e.city, '')) IS NOT DISTINCT FROM me.city
              AND (COALESCE(e.is_ignored, false) = false OR e.ignored_reason = 'queue')
              AND (NULLIF(e.time, '') IS NULL OR me.tm IS NULL OR NULLIF(e.time, '') = me.tm)
              AND split_part(COALESCE(e.source_url, ''), '#', 1) <> me.post_url
              AND NOT EXISTS (
                    SELECT 1
                    FROM dup_group_items a
                    JOIN dup_group_items b ON b.group_id = a.group_id
                    WHERE a.event_id = me.id AND b.event_id = e.id
              )
              -- v6/v7: «другое время — не дубль» must hold for the whole group, not only for the pair. A pair
              -- joins — and since v7 merges — the waiting groups of both sides, so the times on my side and on the
              -- candidate's side together may hold one start time at most (mafia 19:00 and 21:00 next to a post
              -- without time; two groups, one at 19:00, the other at 21:00).
              AND NOT EXISTS (
                    SELECT 1
                    FROM my_times mt,
                         (SELECT NULLIF(e.time, '') AS t
                          UNION
                          SELECT NULLIF(ej.time, '')
                          FROM dup_group_items gi
                          JOIN dup_groups gg ON gg.id = gi.group_id AND gg.status = 'wait'
                          JOIN dup_group_items gj ON gj.group_id = gi.group_id AND COALESCE(gj.reason, '') <> 'excluded'
                          JOIN events ej ON ej.id = gj.event_id
                          WHERE gi.event_id = e.id AND COALESCE(gi.reason, '') <> 'excluded') ct
                    WHERE mt.t IS NOT NULL AND ct.t IS NOT NULL AND mt.t <> ct.t
              )
              AND (%s = false OR e.dup_checked_at IS NOT NULL)
              -- Never reconnect a rejected/AI-negative pair through a third card or a group merge.
              AND NOT EXISTS (
                  SELECT 1 FROM my_members mm
                  JOIN dup_group_items no_a ON no_a.event_id = mm.id
                  JOIN dup_groups no_g ON no_g.id = no_a.group_id AND no_g.status IN ('rejected', 'ai_no')
                  JOIN dup_group_items no_b ON no_b.group_id = no_g.id
                  WHERE no_b.event_id IN (
                      SELECT e.id
                      UNION
                      SELECT gj.event_id FROM dup_group_items gi
                      JOIN dup_groups gg ON gg.id = gi.group_id AND gg.status = 'wait'
                      JOIN dup_group_items gj ON gj.group_id = gi.group_id AND COALESCE(gj.reason, '') <> 'excluded'
                      WHERE gi.event_id = e.id AND COALESCE(gi.reason, '') <> 'excluded'
                  )
              )
            ), named AS (
                SELECT eligible.*, ARRAY(
                    SELECT unnest(title_terms) INTERSECT SELECT unnest(my_title_terms)
                 ) AS shared_terms,
                 CASE WHEN my_time IS NOT NULL AND NULLIF(time, '') = my_time
                      THEN CASE
                        WHEN my_registration = registration_key THEN 'Та же регистрация, дата и время'
                        WHEN (my_registration IS NULL OR registration_key IS NULL)
                         AND same_place AND (cardinality(shared_names) > 0
                             OR (length(title_key) >= 4 AND title_key = my_title_key))
                        THEN 'Совпадают название, место, дата и время'
                      END
                 END AS review_reason
                 FROM eligible
            )
             SELECT id, title, date, time, location, address, price, description, score, same_place, review_reason
            FROM named
            WHERE CASE WHEN %s THEN
                 review_reason IS NULL AND score < %s AND NULLIF(candidate_city, '') IS NOT NULL AND (
                    same_place OR
                    (cardinality(title_terms) > 0 AND title_key = my_title_key) OR
                    (cardinality(shared_terms) >= 2
                     AND 2 * cardinality(shared_terms) >= least(cardinality(title_terms), cardinality(my_title_terms)))
                )
                 ELSE review_reason IS NOT NULL OR score >= %s END
             ORDER BY (review_reason IS NOT NULL) DESC, CASE WHEN %s THEN same_place ELSE false END DESC, score DESC NULLS LAST, id
            LIMIT %s
        """, (event_id, bool(only_checked), bool(supplemental), min_score,
              min_score, bool(supplemental), limit))
        return [dict(row) for row in c.fetchall()]
    except Exception as e:
        logging.error(f"find_dup_candidates error (event {event_id}): {e}")
        return None
    finally:
        conn.close()


# Which one stays (order agreed with the user, 22.10): organizer → has a start time → more of the four fields
# filled (price, address, photo, registration link) → longer description → added later. The start time is a step
# of its own because search sorts a day by it and puts the cards WITHOUT a time at the end of that day — keeping
# such a card as the survivor would bury the whole event (task 17, 04.10).
# The reason shown is the step that actually decided: the first one where a single card was left standing.
# The same list, in the same order, lives in the add-bot (dupPick) — change both together.
def _keep_fullness(r) -> int:
    # v10: the price counts as known when the text field is filled OR the «бесплатно» flag is on — they are two
    # different columns and the card shows either of them as 💰. Counting only the text field made seven copies of
    # «Октоберфест» look equally empty, and the one card that said nothing about the price won on description.
    return sum(1 for v in (
        (r.get('price') or '').strip() or bool(r.get('is_free')),
        (r.get('address') or '').strip(),
        (r.get('photo_id') or '').strip() or r.get('media_message_id'),
        (r.get('reg_link') or '').strip(),
    ) if v)


_KEEP_CRITERIA = [
    ('от организатора',    lambda r: 1 if r.get('added_by_user') is not None else 0),
    ('указано время',      lambda r: 1 if (r.get('time') or '').strip() else 0),
    ('заполнена полнее',   _keep_fullness),
    ('описание подробнее', lambda r: len(r.get('description') or '')),
    ('добавлено позже',    lambda r: r['created_at'].timestamp() if r.get('created_at') else 0),
    ('добавлено позже',    lambda r: r['id']),
]


def pick_keep(rows: list):
    """(row, why) — the survivor and the step that decided. Narrows the field criterion by criterion: whoever is
    best at a step stays, and the step on which one card is left is the one named as the reason."""
    rows = [r for r in rows if r]
    if not rows:
        return None, ''
    if len(rows) == 1:
        return rows[0], 'осталась одна'
    for why, key in _KEEP_CRITERIA:
        best = max(key(r) for r in rows)
        top = [r for r in rows if key(r) == best]
        if len(top) == 1:
            return top[0], why
        rows = top
    return rows[0], 'добавлено позже'


def _recompute_keep(c, group_id: int):
    """Picks the survivor of the group and writes a short reason into dup_groups.keep_id / items."""
    c.execute("""
        SELECT id, added_by_user, time, price, is_free, address, photo_id, media_message_id, reg_link,
               description, created_at
        FROM events
        WHERE id IN (SELECT event_id FROM dup_group_items
                     WHERE group_id = %s AND COALESCE(reason, '') <> 'excluded')
    """, (group_id,))
    row, why = pick_keep([dict(r) for r in c.fetchall()])
    if not row:
        return None
    c.execute('UPDATE dup_groups SET keep_id = %s WHERE id = %s', (row['id'], group_id))
    # v7: the survivor may change (a merge, a better card joined) — the old «оставляем: …» mark goes away
    c.execute("""
        UPDATE dup_group_items SET reason = ''
        WHERE group_id = %s AND event_id <> %s AND COALESCE(reason, '') LIKE 'оставляем:%%'
    """, (group_id, row['id']))
    c.execute("""
        UPDATE dup_group_items SET reason = %s
        WHERE group_id = %s AND event_id = %s AND COALESCE(reason, '') <> 'excluded'
    """, (f'оставляем: {why}', group_id, row['id']))
    return row['id']


def create_or_join_group(day: str, city, new_id: int, other_id: int, score: float,
                         by_ai: bool, reason: str, requires_review: bool = False):
    """v7: returns {'group_id', 'joined', 'merged', 'members'} or None on failure.
    No waiting group on either side → a new group. One → the pair joins it. Two or more (the pair links two
    piles of copies of the same event) → they are merged into the oldest one: rows move over, the others get
    status 'merged' and keep no rows. A row the admin took out («➖ Убрать лишнее», reason 'excluded') stays
    taken out — moving or re-pairing never brings it back. members = ids in the group, excluded ones left out."""
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"create_or_join_group connect error: {e}")
        return None
    c = conn.cursor()
    try:
        c.execute("""
            SELECT g.id, g.requires_review FROM dup_groups g
            WHERE g.status = 'wait' AND EXISTS (
                SELECT 1 FROM dup_group_items i WHERE i.group_id = g.id
                AND i.event_id IN (%s, %s) AND COALESCE(i.reason, '') <> 'excluded'
            )
            ORDER BY g.id FOR UPDATE
        """, (new_id, other_id))
        waiting = c.fetchall()
        ids = [r['id'] for r in waiting]
        requires_review = bool(requires_review or any(r['requires_review'] for r in waiting))
        merged = 0
        if ids:
            group_id = ids[0]
            for gid in ids[1:]:
                c.execute("""
                    INSERT INTO dup_group_items (group_id, event_id, score, by_ai, reason, hidden)
                    SELECT %s, event_id, score, by_ai, reason, hidden FROM dup_group_items WHERE group_id = %s
                    ON CONFLICT (group_id, event_id) DO UPDATE
                        SET reason = CASE WHEN COALESCE(dup_group_items.reason, '') = 'excluded'
                                            OR COALESCE(excluded.reason, '') = 'excluded'
                                          THEN 'excluded' ELSE dup_group_items.reason END
                """, (group_id, gid))
                c.execute('DELETE FROM dup_group_items WHERE group_id = %s', (gid,))
                c.execute("""
                    UPDATE dup_groups SET status = 'merged', keep_id = NULL, decided_at = now() WHERE id = %s
                """, (gid,))
                merged += 1
        else:
            c.execute('INSERT INTO dup_groups (day, city) VALUES (%s, %s) RETURNING id', (day, city))
            group_id = c.fetchone()['id']
        # The hold survives joins/merges, including a later high-score automatic candidate.
        if requires_review:
            c.execute('UPDATE dup_groups SET requires_review = true WHERE id = %s', (group_id,))
        c.execute("""
            INSERT INTO dup_group_items (group_id, event_id, score, by_ai, reason)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (group_id, event_id) DO NOTHING
        """, (group_id, other_id, None, False, ''))
        c.execute("""
            INSERT INTO dup_group_items (group_id, event_id, score, by_ai, reason)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (group_id, event_id) DO UPDATE
                SET score = excluded.score, by_ai = excluded.by_ai,
                    reason = CASE WHEN COALESCE(dup_group_items.reason, '') = 'excluded'
                                  THEN 'excluded' ELSE excluded.reason END
        """, (group_id, new_id, round(float(score), 3), by_ai, (reason or '')[:200]))
        _recompute_keep(c, group_id)
        c.execute("""
            SELECT event_id FROM dup_group_items WHERE group_id = %s AND COALESCE(reason, '') <> 'excluded'
        """, (group_id,))
        members = {r['event_id'] for r in c.fetchall()}
        conn.commit()
        logging.info(f"Дубли: {'дописано в группу' if ids else 'новая группа'} {group_id}"
                     f"{f', слито групп {merged}' if merged else ''} "
                     f"({new_id} ↔ {other_id}, похожесть {score:.2f})")
        return {'group_id': group_id, 'joined': bool(ids), 'merged': merged,
                'members': members, 'requires_review': requires_review}
    except Exception as e:
        conn.rollback()
        logging.error(f"create_or_join_group error ({new_id} ↔ {other_id}): {e}")
        return None
    finally:
        conn.close()


def record_not_dup(day: str, city, a_id: int, b_id: int, why: str) -> bool:
    """v7: the judge said «разные» — remember it as a closed pair (dup_groups.status 'ai_no', two rows), so the
    same pair is never sent to the judge again: find_dup_candidates skips pairs that share any group. Not shown
    in the add-bot (it lists only 'wait')."""
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"record_not_dup connect error: {e}")
        return False
    c = conn.cursor()
    try:
        c.execute("""
            INSERT INTO dup_groups (day, city, status, decided_at) VALUES (%s, %s, 'ai_no', now()) RETURNING id
        """, (day, city))
        gid = c.fetchone()['id']
        c.execute("""
            INSERT INTO dup_group_items (group_id, event_id, by_ai, reason)
            VALUES (%s, %s, true, %s), (%s, %s, true, %s)
            ON CONFLICT (group_id, event_id) DO NOTHING
        """, (gid, a_id, (why or '')[:200], gid, b_id, (why or '')[:200]))
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logging.error(f"record_not_dup error ({a_id} ↔ {b_id}): {e}")
        return False
    finally:
        conn.close()


def _hide_dup_group(c, group_id: int, keep_id: int) -> int:
    c.execute("""
        UPDATE events SET is_ignored = true, ignored_reason = 'duplicate', dup_of = %s
        WHERE id IN (SELECT event_id FROM dup_group_items
                     WHERE group_id = %s AND COALESCE(reason, '') <> 'excluded')
          AND id <> %s
          AND (COALESCE(is_ignored, false) = false OR ignored_reason = 'queue')
        RETURNING id
    """, (keep_id, group_id, keep_id))
    hidden = [r['id'] for r in c.fetchall()]
    if hidden:
        c.execute("""
            UPDATE dup_group_items SET hidden = true
            WHERE group_id = %s AND event_id = ANY(%s)
        """, (group_id, hidden))
    c.execute("UPDATE dup_groups SET status = 'auto', decided_at = now() WHERE id = %s", (group_id,))
    return len(hidden)


def hide_losers(group_id: int) -> int:
    """Automatic mode only (bot_settings.dup_auto = on). Hides everyone in the group but the survivor.
    Hidden, not deleted: ignored_reason = 'duplicate' and dup_of points at the survivor."""
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"hide_losers connect error: {e}")
        return 0
    c = conn.cursor()
    try:
        c.execute("""SELECT keep_id FROM dup_groups
                     WHERE id = %s AND status = 'wait' AND requires_review = false
                     FOR UPDATE""", (group_id,))
        row = c.fetchone()
        keep_id = row['keep_id'] if row else None
        if not keep_id:
            return 0
        hidden = _hide_dup_group(c, group_id, keep_id)
        conn.commit()
        return hidden
    except Exception as e:
        conn.rollback()
        logging.error(f"hide_losers error (group {group_id}): {e}")
        return 0
    finally:
        conn.close()


def auto_approve_waiting_dup_groups() -> int:
    """Approve today's and future waiting groups using their saved winner."""
    conn = get_conn()
    try:
        c = conn.cursor()
        c.execute(f"""
            SELECT id, keep_id FROM dup_groups
            WHERE status = 'wait' AND day >= {_TODAY_MSK} AND keep_id IS NOT NULL
              AND EXISTS (SELECT 1 FROM bot_settings WHERE key = 'dup_auto' AND value = 'all')
            ORDER BY day, id
            FOR UPDATE SKIP LOCKED
        """)
        groups = c.fetchall()
        for group in groups:
            _hide_dup_group(c, group['id'], group['keep_id'])
        conn.commit()
        return len(groups)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def mark_dup_checked(event_id: int):
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"mark_dup_checked connect error: {e}")
        return False
    c = conn.cursor()
    try:
        c.execute('UPDATE events SET dup_checked_at = now() WHERE id = %s', (event_id,))
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logging.error(f"mark_dup_checked error: {e}")
        return False
    finally:
        conn.close()


# ===== v6: old events (task 56) — everything that was in the base before the duplicate check existed =====
# «Old» = a future event, visible in search (or waiting in the 3-day queue), never checked: dup_checked_at is
# empty. The parser marks its new events itself, so after the first full pass only add-bot events and the
# events the parser could not finish (judge budget, Cloudflare down) show up here.
_OLD_WHERE = f"""
    e.dup_checked_at IS NULL
    AND COALESCE(e.date, '') <> ''
    AND e.date >= {_TODAY_MSK}
    AND (COALESCE(e.is_ignored, false) = false OR e.ignored_reason = 'queue')
"""


def list_old_unchecked(limit: int) -> list:
    """Nearest dates first: those leave the base soonest and matter to users right now."""
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"list_old_unchecked connect error: {e}")
        return []
    c = conn.cursor()
    try:
        c.execute(f"""
            SELECT e.id, e.title, e.date, e.time, e.location, e.address, e.price, e.description,
                   COALESCE(NULLIF(e.city_parsed->>0, ''), NULLIF(e.city, '')) AS city,
                   (v.event_id IS NOT NULL) AS has_vec
            FROM events e
            LEFT JOIN event_vectors v ON v.event_id = e.id
            WHERE {_OLD_WHERE}
            ORDER BY e.date, e.id
            LIMIT %s
        """, (limit,))
        return [dict(row) for row in c.fetchall()]
    except Exception as e:
        logging.error(f"list_old_unchecked error: {e}")
        return []
    finally:
        conn.close()


def count_old_unchecked():
    """None if the base did not answer — the report then says «не удалось посчитать», not «0»."""
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"count_old_unchecked connect error: {e}")
        return None
    c = conn.cursor()
    try:
        c.execute(f"SELECT count(*) AS n FROM events e WHERE {_OLD_WHERE}")
        return int(c.fetchone()['n'])
    except Exception as e:
        logging.error(f"count_old_unchecked error: {e}")
        return None
    finally:
        conn.close()


_EXTRA_WHERE = f"""
    e.dup_extra_checked_at IS NULL
    AND COALESCE(e.date, '') <> '' AND e.date >= {_TODAY_MSK}
    AND (COALESCE(e.is_ignored, false) = false OR e.ignored_reason = 'queue')
"""


def list_extra_unchecked(limit: int, event_ids=None) -> list:
    """Independent progress marker: no reset of normal checks or prior pair decisions.
    New-parser runs pass only their own IDs; run_old drains the historical backlog as well.
    The shared predicate leaves incomplete normal checks for the normal queue first."""
    conn = get_conn()
    try:
        c = conn.cursor()
        restrict = 'AND e.id = ANY(%s)' if event_ids is not None else ''
        params = (list(event_ids), limit) if event_ids is not None else (limit,)
        c.execute(f"""
            SELECT e.id, e.title, e.date, e.time, e.location, e.address, e.price, e.description,
                   COALESCE(NULLIF(e.city_parsed->>0, ''), NULLIF(e.city, '')) AS city,
                   (v.event_id IS NOT NULL) AS has_vec
            FROM events e LEFT JOIN event_vectors v ON v.event_id = e.id
            WHERE {_EXTRA_WHERE} AND e.dup_checked_at IS NOT NULL {restrict}
            ORDER BY e.date, e.id LIMIT %s
        """, params)
        return [dict(row) for row in c.fetchall()]
    finally:
        conn.close()


def count_extra_unchecked() -> int:
    conn = get_conn()
    try:
        c = conn.cursor()
        c.execute(f'SELECT count(*) AS n FROM events e WHERE {_EXTRA_WHERE}')
        return int(c.fetchone()['n'])
    finally:
        conn.close()


def mark_extra_checked(event_id: int):
    conn = get_conn()
    try:
        c = conn.cursor()
        c.execute('UPDATE events SET dup_extra_checked_at = now() WHERE id = %s', (event_id,))
        conn.commit()
    finally:
        conn.close()


def count_waiting_dup_groups() -> int:
    conn = get_conn()
    try:
        c = conn.cursor()
        c.execute(f"SELECT count(*) AS n FROM dup_groups WHERE status = 'wait' AND day >= {_TODAY_MSK}")
        return int(c.fetchone()['n'])
    finally:
        conn.close()


def expire_past_dup_groups() -> int:
    """Groups whose day has passed and nobody decided: status 'expired'. Events are not touched.
    The add-bot shows only status 'wait', so the «🧩 Дубли (N)» counter stops growing with dead groups."""
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"expire_past_dup_groups connect error: {e}")
        return 0
    c = conn.cursor()
    try:
        c.execute(f"""
            UPDATE dup_groups SET status = 'expired', decided_at = now()
            WHERE status = 'wait' AND COALESCE(day, '') <> '' AND day < {_TODAY_MSK}
            RETURNING id
        """)
        n = len(c.fetchall())
        conn.commit()
        return n
    except Exception as e:
        conn.rollback()
        logging.error(f"expire_past_dup_groups error: {e}")
        return 0
    finally:
        conn.close()


def get_setting(key: str, default=None):
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"get_setting connect error: {e}")
        return default
    c = conn.cursor()
    try:
        c.execute('SELECT value FROM bot_settings WHERE key = %s', (key,))
        row = c.fetchone()
        return row['value'] if row and row['value'] is not None else default
    except Exception as e:
        logging.error(f"get_setting error ({key}): {e}")
        return default
    finally:
        conn.close()


def set_setting(key: str, value: str) -> bool:
    try:
        conn = get_conn()
    except Exception as e:
        logging.error(f"set_setting connect error: {e}")
        return False
    c = conn.cursor()
    try:
        c.execute('''
            INSERT INTO bot_settings (key, value) VALUES (%s, %s)
            ON CONFLICT (key) DO UPDATE SET value = excluded.value
        ''', (key, value))
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logging.error(f"set_setting error ({key}): {e}")
        return False
    finally:
        conn.close()


class ParserPass:
    """Persistent channel cursor; a session lock prevents concurrent pass owners."""
    def __init__(self, scope):
        self.scope = scope
        self.conn = None
        self.locked = False

    def __enter__(self):
        self.conn = get_conn()
        try:
            with self.conn.cursor() as c:
                c.execute("SELECT pg_try_advisory_lock(hashtext(%s)) AS locked", ('parser-pass:' + self.scope,))
                self.locked = c.fetchone()['locked']
            self.conn.commit()
            return self
        except Exception:
            self.conn.close()
            raise

    def begin(self, channels, backup):
        with self.conn.cursor() as c:
            c.execute("""
                SELECT *, completed_at >= day_start AS done_today, started_at >= day_start AS started_today
                FROM parser_passes CROSS JOIN
                    (SELECT date_trunc('day',now() AT TIME ZONE 'Europe/Moscow') AT TIME ZONE 'Europe/Moscow' AS day_start) d
                WHERE scope=%s
            """, (self.scope,))
            row = c.fetchone()
            if row and row['completed_at'] is None and row['channels'] and (
                row['next_index'] < len(row['channels']) or row['started_today']
            ):
                self.next_index = row['next_index']
                self.channels = row['channels']
                self.retry_channels = row['retry_channels']
                self.conn.commit()
                return self.channels
            if row and backup and row['done_today']:
                self.conn.commit()
                return None
            c.execute("""
                INSERT INTO parser_passes(scope,channels,next_index,completed_at,retry_channels)
                VALUES (%s,%s::jsonb,0,NULL,'[]'::jsonb)
                ON CONFLICT(scope) DO UPDATE SET channels=excluded.channels,next_index=0,
                    completed_at=NULL,started_at=now(),updated_at=now(),retry_channels='[]'::jsonb
            """, (self.scope,json.dumps(channels)))
        self.conn.commit()
        self.next_index = 0
        self.channels = channels
        self.retry_channels = []
        return channels

    def advance(self, index, *, failed=None, recovered=None):
        retries = list(self.retry_channels)
        if failed is not None and failed not in retries:
            retries.append(failed)
        if recovered in retries:
            retries.remove(recovered)

        with self.conn.cursor() as c:
            c.execute("""
                UPDATE parser_passes SET next_index=%s, updated_at=now(), retry_channels=%s::jsonb,
                    completed_at=CASE WHEN %s THEN now() ELSE NULL END WHERE scope=%s
            """, (index,json.dumps(retries),index>=len(self.channels) and not retries,self.scope))
        self.conn.commit()
        self.next_index = index
        self.retry_channels = retries

    def __exit__(self, *args):
        if self.conn:
            try:
                self.conn.rollback()
                if self.locked:
                    with self.conn.cursor() as c:
                        c.execute("SELECT pg_advisory_unlock(hashtext(%s))", ('parser-pass:' + self.scope,))
                    self.conn.commit()
            finally:
                self.conn.close()
