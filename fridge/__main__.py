import asyncio
import logging

from .bot import FridgeBot
from .config import load_config
from .storage import Store


async def main() -> None:
    config = load_config()
    default_times = [t.replace(tzinfo=None) for t in config.reminder_times]
    async with FridgeBot(config, Store(config.db_path, default_times)) as bot:
        await bot.start(config.discord_token)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main())
