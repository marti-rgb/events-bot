# scheduler.py — v2
# v2 (2026-12-02): Notify the admin if initialization fails before the parser starts.
import logging
from database import init_db
from parser import run_parser
from notify import notify

async def start_scheduler():
    try:
        init_db()
    except Exception as exc:
        await notify(f"⚠️ Парсер не начал обход каналов: не удалось подключиться к базе или подготовить её. {type(exc).__name__}")
        raise
    logging.info("БД инициализирована")
    await run_parser()
