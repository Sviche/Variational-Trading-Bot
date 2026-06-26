"""
Batch Orchestrator - Центральная система управления торговлей для Variational

Архитектура:
┌─────────────────────────────────────────────────────────┐
│ Account Pool (100 аккаунтов)                            │
│ [Available: 60] [In Trade: 25] [Cooldown: 15]          │
└─────────────────────────────────────────────────────────┘
                     ↓
         ┌───────────────────────┐
         │  Batch Generator      │ ← Создает задачи каждые N сек
         └───────────────────────┘
                     ↓
         ┌───────────────────────┐
         │   Task Queue          │ ← Буфер задач
         │  [Task1, Task2, ...]  │
         └───────────────────────┘
                     ↓
         ┌─────────────────────────────┐
         │  Worker Pool (3-5 workers)  │ ← Параллельная обработка
         └─────────────────────────────┘
                     ↓
         [Open → Monitor → Close → Release to Pool]
"""

import asyncio
import time
import random
from typing import List, Dict, Optional, Any
from dataclasses import dataclass, field
from datetime import datetime

from modules.core.logger import setup_logger
from modules.core.account_pool import AccountPool, PooledAccount
from modules.core.batch_trader import BatchTrader, AccountBatch
from modules.helpers.price_manager import PriceManager
from modules.helpers.account_manager import AccountManager
from modules.data.database import DatabaseManager

from settings import TRADING_SETTINGS, DELAYS


@dataclass
class TradingTask:
    """Задача на открытие позиций"""
    task_id: str
    accounts: List[PooledAccount]
    market: str
    created_at: float = field(default_factory=time.time)
    metadata: Dict = field(default_factory=dict)

    def __repr__(self):
        return f"Task({self.task_id}, {len(self.accounts)} accounts, {self.market})"


@dataclass
class TaskResult:
    """Результат выполнения задачи"""
    task: TradingTask
    success: bool
    positions_opened: int = 0
    positions_closed: int = 0
    pnl: float = 0.0
    execution_time: float = 0.0
    error: Optional[str] = None


class BatchGenerator:
    """
    Генератор батчей из пула аккаунтов.

    Постоянно мониторит пул и создает новые задачи когда:
    - Достаточно свободных аккаунтов
    - Очередь не переполнена
    """

    def __init__(
        self,
        account_pool: AccountPool,
        task_queue: asyncio.Queue,
        markets: List[str],
        batch_size_range: tuple = (5, 7),
        generation_interval: float = 5.0,
        max_queue_size: int = 10,
        logger=None
    ):
        """
        Args:
            account_pool: Пул аккаунтов
            task_queue: Очередь для задач
            markets: Список доступных рынков
            batch_size_range: Диапазон размера батча (min, max)
            generation_interval: Интервал проверки (секунды)
            max_queue_size: Максимальный размер очереди
        """
        self.pool = account_pool
        self.queue = task_queue
        self.markets = markets
        self.batch_size_range = batch_size_range
        self.generation_interval = generation_interval
        self.max_queue_size = max_queue_size
        self.logger = logger or setup_logger()

        self.running = False
        self.tasks_generated = 0

    async def run(self):
        """Основной цикл генерации"""
        self.running = True
        self.logger.info("BatchGenerator started")

        while self.running:
            try:
                # Обновляем статусы кулдаунов
                self.pool.update_cooldowns()

                await self._generate_batch()

            except Exception as e:
                self.logger.error(f"Error in batch generation: {e}")

            await asyncio.sleep(self.generation_interval)

    async def _generate_batch(self):
        """Попытка создать новый батч"""

        # Проверить размер очереди
        if self.queue.qsize() >= self.max_queue_size:
            self.logger.debug(
                f"Queue full ({self.queue.qsize()}/{self.max_queue_size}), skipping"
            )
            return

        # Случайный размер батча
        batch_size = random.randint(*self.batch_size_range)

        # Попытка получить аккаунты
        accounts = self.pool.acquire_batch(
            count=batch_size,
            require_valid_jwt=False,
            exclude_with_positions=True
        )

        min_batch_size = self.batch_size_range[0]
        effective_min_size = 2 if min_batch_size > 2 else min_batch_size

        if len(accounts) < effective_min_size:
            stats = self.pool.get_statistics()
            self.logger.debug(
                f"Not enough accounts (need: {batch_size}, "
                f"available: {stats['available']}, busy: {stats['busy']})"
            )
            # Освобождаем если получили но недостаточно
            if accounts:
                self.pool.release_accounts(accounts, cooldown_seconds=0)
            return

        if len(accounts) < min_batch_size:
            self.logger.warning(
                f"Configured minimum batch size is {min_batch_size}, "
                f"but only {len(accounts)} accounts are available. "
                f"Proceeding with a reduced batch."
            )

        # Случайный рынок
        market = random.choice(self.markets)

        # Создать задачу
        task = TradingTask(
            task_id=f"task_{int(time.time() * 1000)}_{random.randint(1000, 9999)}",
            accounts=accounts,
            market=market
        )

        # Добавить в очередь
        await self.queue.put(task)
        self.tasks_generated += 1

        self.logger.debug(f"Generated task: {task}")

    def stop(self):
        """Остановить генератор"""
        self.running = False
        self.logger.info("BatchGenerator stopped")


class TradingWorker:
    """
    Воркер для обработки торговых задач.

    Берет задачи из очереди и выполняет:
    1. Открытие позиций (BatchTrader)
    2. Мониторинг позиций
    3. Закрытие позиций
    4. Возврат аккаунтов в пул
    """

    def __init__(
        self,
        worker_id: int,
        task_queue: asyncio.Queue,
        account_pool: AccountPool,
        db: DatabaseManager,
        price_manager: Optional[PriceManager] = None,
        cooldown_after_trade: int = 60,
        logger=None
    ):
        """
        Args:
            worker_id: ID воркера
            task_queue: Очередь задач
            account_pool: Пул аккаунтов
            db: Менеджер базы данных
            price_manager: Менеджер цен (REST API)
            cooldown_after_trade: Cooldown после сделки (секунды)
        """
        self.worker_id = worker_id
        self.queue = task_queue
        self.pool = account_pool
        self.db = db
        self.price_manager = price_manager
        self.cooldown = cooldown_after_trade
        self.logger = logger or setup_logger()

        self.running = False
        self.tasks_processed = 0
        self.tasks_successful = 0
        self.tasks_failed = 0

        # BatchTrader для каждого воркера
        self.trader: Optional[BatchTrader] = None

    async def run(self):
        """Основной цикл обработки задач"""
        self.running = True
        self.logger.info(f"Worker {self.worker_id} started")

        # Создаем трейдер
        self.trader = BatchTrader(
            pool=self.pool,
            db=self.db,
            logger=self.logger,
            price_manager=self.price_manager
        )

        while self.running:
            try:
                # Взять задачу из очереди
                task = await asyncio.wait_for(self.queue.get(), timeout=1.0)

                # Обработать задачу
                result = await self._process_task(task)

                # Обновить статистику
                self.tasks_processed += 1
                if result.success:
                    self.tasks_successful += 1
                else:
                    self.tasks_failed += 1

                # Отметить задачу как выполненную
                self.queue.task_done()

            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.logger.error(f"Worker {self.worker_id} error: {e}")

    async def _process_task(self, task: TradingTask) -> TaskResult:
        """Обработать задачу"""
        start_time = time.time()

        try:
            result = await self._execute_trading(task)
            return result

        except asyncio.CancelledError:
            # Graceful shutdown - освобождаем аккаунты
            for acc in task.accounts:
                self.pool.release_account(acc.name, cooldown_seconds=0)
            raise

        except Exception as e:
            execution_time = time.time() - start_time
            self.logger.error(
                f"Worker {self.worker_id} failed {task} "
                f"after {execution_time:.1f}s: {e}"
            )

            # Освобождаем аккаунты
            for acc in task.accounts:
                self.pool.release_account(acc.name, error=str(e))

            return TaskResult(
                task=task,
                success=False,
                execution_time=execution_time,
                error=str(e)
            )

    async def _execute_trading(self, task: TradingTask) -> TaskResult:
        """Выполнить полный цикл торговли"""
        start_time = time.time()

        # Разделяем аккаунты на лонги и шорты
        min_longs, max_longs = TRADING_SETTINGS['long_accounts_range']
        max_possible_longs = max(1, len(task.accounts) - 1)
        min_longs = min(min_longs, max_possible_longs)
        max_longs = min(max_longs, max_possible_longs)
        long_count = random.randint(
            min_longs,
            max_longs
        )

        random.shuffle(task.accounts)
        longs = task.accounts[:long_count]
        shorts = task.accounts[long_count:]

        # Создаем батч
        batch = AccountBatch(
            long_accounts=longs,
            short_accounts=shorts,
            market=task.market,
            created_at=datetime.now()
        )

        # Торгуем
        if self.trader is None:
            raise Exception("Trader not initialized")

        await self.trader.trade_batch(batch)

        # Собираем результат
        stats = self.trader.get_statistics()
        execution_time = time.time() - start_time

        return TaskResult(
            task=task,
            success=True,
            positions_opened=batch.total_accounts,
            positions_closed=batch.total_accounts,
            pnl=stats.get('total_pnl', 0),
            execution_time=execution_time
        )

    def stop(self):
        """Остановить воркер"""
        self.running = False


class BatchOrchestrator:
    """
    Центральный оркестратор торговли.

    Управляет:
    - Пулом аккаунтов
    - Генератором батчей
    - Пулом воркеров
    - Graceful shutdown
    """

    def __init__(
        self,
        db: DatabaseManager,
        num_workers: int = 3,
        generation_interval: float = 10.0,
        max_queue_size: int = 5,
        logger=None
    ):
        """
        Args:
            db: Менеджер базы данных
            num_workers: Количество воркеров
            generation_interval: Интервал генерации батчей
            max_queue_size: Размер очереди задач
        """
        self.db = db
        self.num_workers = num_workers
        self.generation_interval = generation_interval
        self.max_queue_size = max_queue_size
        self.logger = logger or setup_logger()

        # Компоненты
        self.pool: Optional[AccountPool] = None
        self.price_manager: Optional[PriceManager] = None
        self.task_queue: asyncio.Queue = asyncio.Queue()
        self.generator: Optional[BatchGenerator] = None
        self.workers: List[TradingWorker] = []

        # Состояние
        self.running = False
        self._shutdown_event = asyncio.Event()

        # Статистика
        self.start_time: Optional[datetime] = None
        self.total_batches = 0
        self.total_pnl = 0.0

    async def initialize(self):
        """Инициализация всех компонентов"""
        self.logger.info("Initializing BatchOrchestrator...")

        # Для прямого запуска оркестратора (в т.ч. --single-batch)
        # сначала синхронизируем локальные ключи/прокси в БД.
        account_manager = AccountManager(db=self.db, logger=self.logger)
        account_manager.sync_to_database()

        # Инициализируем пул аккаунтов
        self.pool = AccountPool(db=self.db, logger=self.logger)
        await self.pool.initialize()

        if self.pool.total_count == 0:
            raise Exception("No accounts available in pool")

        # Price Manager для цен (REST API)
        from modules.core.constants import USE_PRICE_API
        if USE_PRICE_API:
            self.price_manager = PriceManager(logger=self.logger)
            # REST API получает все рынки сразу, подписка не нужна

        # Генератор батчей
        self.generator = BatchGenerator(
            account_pool=self.pool,
            task_queue=self.task_queue,
            markets=TRADING_SETTINGS['markets'],
            batch_size_range=tuple(TRADING_SETTINGS['batch_size_range']),
            generation_interval=self.generation_interval,
            max_queue_size=self.max_queue_size,
            logger=self.logger
        )

        # Воркеры
        cooldown = DELAYS.get('between_trades', {}).get('min', 60)
        for i in range(self.num_workers):
            worker = TradingWorker(
                worker_id=i + 1,
                task_queue=self.task_queue,
                account_pool=self.pool,
                db=self.db,
                price_manager=self.price_manager,
                cooldown_after_trade=cooldown,
                logger=self.logger
            )
            self.workers.append(worker)

        self.logger.success(
            f"Orchestrator initialized | accounts={self.pool.total_count} | "
            f"workers={self.num_workers} | markets={TRADING_SETTINGS['markets']}"
        )

    async def start(self):
        """Запустить оркестратор"""
        self.running = True
        self.start_time = datetime.now()
        self._shutdown_event.clear()

        self.logger.info("Starting BatchOrchestrator...")

        tasks = []

        # Price Manager
        if self.price_manager:
            tasks.append(asyncio.create_task(self.price_manager.start()))

        # Генератор
        if self.generator is None:
            raise Exception("Generator not initialized")
        tasks.append(asyncio.create_task(self.generator.run()))

        # Воркеры
        for worker in self.workers:
            tasks.append(asyncio.create_task(worker.run()))

        self.logger.success("BatchOrchestrator started")

        # Ждем shutdown
        try:
            await self._shutdown_event.wait()
        except asyncio.CancelledError:
            pass

        # Останавливаем все
        await self.stop()

        # Отменяем таски
        for task in tasks:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def stop(self):
        """Остановить оркестратор"""
        if not self.running:
            return

        self.logger.info("Stopping BatchOrchestrator...")
        self.running = False

        # Останавливаем генератор
        if self.generator:
            self.generator.stop()

        # Останавливаем воркеров
        for worker in self.workers:
            worker.stop()

        # Аварийно закрываем позиции
        await self._emergency_close_all()

        # Отключаем Price Manager
        if self.price_manager:
            await self.price_manager.stop()

        self.logger.info("BatchOrchestrator stopped")

    async def _emergency_close_all(self):
        """Аварийное закрытие всех позиций"""
        self.logger.warning("Emergency closing all positions...")

        for worker in self.workers:
            if worker.trader:
                await worker.trader.emergency_close_all()

    def request_shutdown(self):
        """Запросить graceful shutdown"""
        self._shutdown_event.set()

    def get_statistics(self) -> Dict[str, Any]:
        """Получить статистику"""
        uptime = 0
        if self.start_time:
            uptime = (datetime.now() - self.start_time).total_seconds()

        pool_stats = self.pool.get_statistics() if self.pool else {}

        worker_stats = {
            'total_tasks': sum(w.tasks_processed for w in self.workers),
            'successful_tasks': sum(w.tasks_successful for w in self.workers),
            'failed_tasks': sum(w.tasks_failed for w in self.workers)
        }

        return {
            'uptime_seconds': uptime,
            'running': self.running,
            'queue_size': self.task_queue.qsize(),
            'tasks_generated': self.generator.tasks_generated if self.generator else 0,
            'pool': pool_stats,
            'workers': worker_stats
        }

    async def run_single_batch(self, market: Optional[str] = None):
        """
        Выполнить один батч (для тестирования).

        Args:
            market: Рынок (опционально)
        """
        if self.pool is None:
            await self.initialize()

        if self.pool is None:
            raise Exception("Failed to initialize account pool")

        trader = BatchTrader(
            pool=self.pool,
            db=self.db,
            logger=self.logger,
            price_manager=self.price_manager
        )

        batch = trader.create_batch(market=market)
        if batch:
            await trader.trade_batch(batch)

        return trader.get_statistics()
