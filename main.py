"""
Variational Bot - Main Entry Point

Автоматический торговый бот для Variational Protocol (Arbitrum DEX)
с батч-хеджированием позиций.

Usage:
    python main.py                  # Запуск бота
    python main.py --onboard        # Только онбординг аккаунтов
    python main.py --single-batch   # Один тестовый батч
"""

import asyncio
import signal
import sys
import argparse
from datetime import datetime

from modules.core.logger import setup_logger
from modules.data.database import DatabaseManager
from modules.core.account_pool import AccountPool
from modules.core.batch_orchestrator import BatchOrchestrator
from modules.helpers.account_manager import AccountManager
from modules.helpers.account_onboarding import AccountOnboarding

from settings import (
    TRADING_SETTINGS,
    POSITION_MANAGEMENT,
    DELAYS,
    LOG_SETTINGS,
    REFERRAL_CODE
)


# ASCII Logo
LOGO = r"""
 _    __           _       __  _                   __   ____        __
| |  / /___ ______(_)___ _/ /_(_)___  ____  ____ _/ /  / __ )____  / /_
| | / / __ `/ ___/ / __ `/ __/ / __ \/ __ \/ __ `/ /  / __  / __ \/ __/
| |/ / /_/ / /  / / /_/ / /_/ / /_/ / / / / /_/ / /  / /_/ / /_/ / /_
|___/\__,_/_/  /_/\__,_/\__/_/\____/_/ /_/\__,_/_/  /_____/\____/\__/

          Automated Trading Bot for Variational Protocol
                    Batch Hedging System v0.1
"""


def print_logo():
    """Вывести лого"""
    print("\033[96m" + LOGO + "\033[0m")
    print()


def print_settings(logger):
    """Вывести текущие настройки"""
    logger.info("=" * 60)
    logger.info("TRADING SETTINGS")
    logger.info("=" * 60)
    logger.info(f"Markets: {TRADING_SETTINGS['markets']}")
    logger.info(f"Batch size: {TRADING_SETTINGS['batch_size_range']}")
    logger.info(f"Long accounts: {TRADING_SETTINGS['long_accounts_range']}")
    logger.info(f"Batch size USD: {TRADING_SETTINGS['batch_size_usd']}")
    logger.info(f"Hold time: {POSITION_MANAGEMENT['holding_time_range']}s")
    logger.info("=" * 60)


async def run_onboarding(logger):
    """Запустить онбординг аккаунтов"""
    logger.info("Starting account onboarding...")

    db = DatabaseManager(logger=logger)

    onboarding = AccountOnboarding(
        db=db,
        logger=logger,
        referral_code=REFERRAL_CODE
    )

    successful, total = await onboarding.onboard_from_files()

    logger.info(f"Onboarding complete | successful={successful}/{total}")

    return successful, total


async def run_single_batch(logger):
    """Запустить один тестовый батч"""
    logger.info("Running single test batch...")

    db = DatabaseManager(logger=logger)

    orchestrator = BatchOrchestrator(
        db=db,
        num_workers=1,
        logger=logger
    )

    await orchestrator.initialize()
    stats = await orchestrator.run_single_batch()

    logger.info(f"Single batch complete | stats={stats}")

    return stats


async def run_bot(logger):
    """Основной запуск бота"""
    print_logo()
    
    # Небольшая задержка после лого
    await asyncio.sleep(1)
    
    print_settings(logger)
    
    # Задержка перед инициализацией
    await asyncio.sleep(2)
    
    logger.info("Инициализация базы данных...")
    db = DatabaseManager(logger=logger)
    await asyncio.sleep(1)

    # Проверяем наличие аккаунтов
    logger.info("Загрузка аккаунтов...")
    account_manager = AccountManager(db=db, logger=logger)
    account_stats = account_manager.get_account_count()

    logger.info(f"Account statistics: {account_stats}")

    # Синхронизируем аккаунты из файлов
    await asyncio.sleep(1)
    account_manager.sync_to_database()
    account_stats = account_manager.get_account_count()
    await asyncio.sleep(1)

    # Создаем экземпляр onboarding для всех операций
    onboarding = AccountOnboarding(
        db=db,
        logger=logger,
        referral_code=REFERRAL_CODE
    )

    # Проверяем есть ли незарегистрированные аккаунты
    if account_stats.get('unregistered', 0) > 0:
        logger.warning(
            f"Found {account_stats['unregistered']} unregistered accounts! "
            f"Starting auto-onboarding in 3 seconds..."
        )
        await asyncio.sleep(3)

        # Запускаем онбординг
        successful, total = await onboarding.onboard_from_files()

        logger.info(f"Onboarding complete | successful={successful}/{total}")

        # Обновляем статистику
        account_stats = account_manager.get_account_count()
    
    # AUTO_DEPOSIT функциональность отключена (не работает)

    # Проверяем есть ли зарегистрированные аккаунты
    if account_stats.get('registered', 0) == 0:
        logger.error("No registered accounts available for trading. Exiting.")
        return

    # Создаем оркестратор
    orchestrator = BatchOrchestrator(
        db=db,
        num_workers=TRADING_SETTINGS.get('num_workers', 3),
        generation_interval=DELAYS.get('batch_generation_interval', 30),
        max_queue_size=TRADING_SETTINGS.get('max_queue_size', 5),
        logger=logger
    )

    # Настраиваем graceful shutdown
    shutdown_requested = False

    def signal_handler(sig, frame):
        nonlocal shutdown_requested
        if shutdown_requested:
            logger.warning("Force exit requested!")
            sys.exit(1)

        logger.warning("Shutdown requested (Ctrl+C). Closing positions...")
        shutdown_requested = True
        orchestrator.request_shutdown()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        # Инициализируем
        await orchestrator.initialize()

        # Запускаем
        logger.success("Bot started! Press Ctrl+C to stop gracefully.")
        await orchestrator.start()

    except KeyboardInterrupt:
        pass
    except Exception as e:
        logger.error(f"Bot error: {e}")
    finally:
        # Выводим финальную статистику
        stats = orchestrator.get_statistics()
        logger.info("=" * 60)
        logger.info("FINAL STATISTICS")
        logger.info("=" * 60)
        logger.info(f"Uptime: {stats['uptime_seconds']:.0f} seconds")
        logger.info(f"Tasks generated: {stats['tasks_generated']}")
        logger.info(f"Tasks processed: {stats['workers']['total_tasks']}")
        logger.info(f"Successful: {stats['workers']['successful_tasks']}")
        logger.info(f"Failed: {stats['workers']['failed_tasks']}")
        logger.info("=" * 60)

        logger.info("Bot stopped")


def main():
    """Entry point"""
    parser = argparse.ArgumentParser(
        description="Variational Trading Bot"
    )
    parser.add_argument(
        '--onboard',
        action='store_true',
        help='Only run account onboarding'
    )
    parser.add_argument(
        '--single-batch',
        action='store_true',
        help='Run a single test batch'
    )
    parser.add_argument(
        '--debug',
        action='store_true',
        help='Enable debug logging'
    )

    args = parser.parse_args()

    # Setup logger
    log_level = "DEBUG" if args.debug else LOG_SETTINGS.get('log_level', 'INFO')
    logger = setup_logger(level=log_level)

    # Run appropriate mode
    if args.onboard:
        asyncio.run(run_onboarding(logger))
    elif args.single_batch:
        asyncio.run(run_single_batch(logger))
    else:
        asyncio.run(run_bot(logger))


if __name__ == "__main__":
    main()
