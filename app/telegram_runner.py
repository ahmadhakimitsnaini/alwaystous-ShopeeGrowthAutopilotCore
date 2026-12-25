"""Jalankan konsumen Telegram terpisah dari API dan scheduler."""

import asyncio
import logging

from app.config import get_settings
from app.core.security import configure_http_logging
from app.modules.telegram_bot import run_telegram_polling


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    configure_http_logging()
    settings = get_settings()
    if not settings.telegram_bot_token.strip():
        logging.info("Polling Telegram nonaktif karena token belum diisi.")
        return
    await run_telegram_polling(settings)


if __name__ == "__main__":
    asyncio.run(main())
