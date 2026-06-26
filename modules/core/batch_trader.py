"""
Batch Trader - Торговля пачками аккаунтов для Variational Protocol

Адаптировано из Extended-bot с учетом RFQ (Request for Quote) модели Variational.

Ключевые принципы:
- Аккаунты торгуют группами (пачками) от 5 до 7 аккаунтов
- В каждой пачке есть лонг-аккаунты (1-3) и шорт-аккаунты (остальные)
- Количество лонгов ≠ количеству шортов (для хеджирования)

Логика хеджирования:
- batch_size_usd - это размер ВСЕЙ ПАЧКИ, а не одной позиции
- Лонги делят между собой половину этого размера
- Шорты делят между собой вторую половину
- Таким образом: сумма_лонгов = сумма_шортов = batch_size_usd / 2
"""

import asyncio
import random
import time
from decimal import Decimal
from typing import List, Dict, Optional, Any
from dataclasses import dataclass
from datetime import datetime, timedelta

from modules.core.logger import setup_logger
from modules.core.variational_client import VariationalClient
from modules.core.account_pool import AccountPool, PooledAccount
from modules.helpers.price_manager import PriceManager
from modules.helpers.market_limits import get_limits_manager
from modules.data.database import DatabaseManager

from settings import TRADING_SETTINGS, POSITION_MANAGEMENT, DELAYS


def round_to_step(amount: Decimal, step: Decimal) -> Decimal:
    """
    Округлить размер до шага.

    Args:
        amount: Размер
        step: Шаг округления

    Returns:
        Округленный размер
    """
    return (amount // step) * step


def round_to_tick(qty: float, tick_size: float = 0.00001) -> float:
    """
    Округлить количество до min_qty_tick.
    
    Args:
        qty: Количество для округления
        tick_size: Минимальный шаг (по умолчанию 0.00001)
    
    Returns:
        Округленное количество
    
    Example:
        round_to_tick(0.051085782987065315, 0.00001) → 0.05108
    """
    if tick_size <= 0:
        return qty
    
    # Используем Decimal для точного округления без погрешности float
    from decimal import Decimal, ROUND_DOWN
    
    qty_dec = Decimal(str(qty))
    tick_dec = Decimal(str(tick_size))
    
    # Округляем вниз до ближайшего tick
    rounded = (qty_dec // tick_dec) * tick_dec
    
    # Возвращаем float с точным значением
    return float(rounded)


def distribute_amount_randomly(
    total: Decimal,
    num_parts: int,
    variation_range: tuple
) -> List[Decimal]:
    """
    Распределить сумму между частями с рандомизацией размеров.

    Размеры будут отличаться друг от друга, но сумма всегда = total.

    Args:
        total: Общая сумма для распределения
        num_parts: Количество частей
        variation_range: Диапазон вариации [min, max], например [0.1, 0.4]

    Returns:
        Список размеров, сумма которых = total

    Пример:
        distribute_amount_randomly(60, 3, (0.1, 0.4))
        → [15.2, 20.8, 24.0] (сумма = 60)
    """
    if num_parts == 1:
        return [total]

    # Генерируем случайные веса с вариацией
    min_var, max_var = variation_range
    weights = []

    for _ in range(num_parts):
        variation = random.uniform(-max_var, max_var)
        weight = 1.0 + variation
        weight = max(0.3, weight)
        weights.append(weight)

    # Нормализуем веса
    total_weight = sum(weights)
    normalized_weights = [w / total_weight for w in weights]

    # Распределяем сумму
    amounts = [total * Decimal(str(w)) for w in normalized_weights]

    # Корректируем последний элемент
    amounts[-1] = total - sum(amounts[:-1])

    return amounts


@dataclass
class AccountBatch:
    """Пачка аккаунтов для торговли"""
    long_accounts: List[PooledAccount]
    short_accounts: List[PooledAccount]
    market: str
    created_at: datetime

    @property
    def total_accounts(self) -> int:
        return len(self.long_accounts) + len(self.short_accounts)

    @property
    def long_count(self) -> int:
        return len(self.long_accounts)

    @property
    def short_count(self) -> int:
        return len(self.short_accounts)

    @property
    def all_accounts(self) -> List[PooledAccount]:
        return self.long_accounts + self.short_accounts


@dataclass
class OpenPosition:
    """Данные открытой позиции"""
    account_name: str
    market: str
    side: str  # "long" or "short"
    size: float  # В базовом активе
    size_usd: float
    entry_price: float
    opened_at: datetime
    rfq_id: Optional[str] = None
    stop_loss_rfq_id: Optional[str] = None  # RFQ ID стоп-лосс ордера
    stop_loss_price: Optional[float] = None  # Цена триггера стоп-лосса


class BatchTrader:
    """
    Торговля пачками аккаунтов для Variational Protocol.

    Логика работы:
    1. Разделяет аккаунты на пачки (5-7 аккаунтов)
    2. В каждой пачке назначает лонги (1-3) и шорты (остальные)
    3. Открывает позиции через RFQ (get_quote → accept_quote)
    4. Мониторит позиции (TP/SL/время)
    5. Закрывает позиции по условиям
    """

    def __init__(
        self,
        pool: AccountPool,
        db: DatabaseManager,
        logger=None,
        price_manager: Optional[PriceManager] = None
    ):
        """
        Инициализация трейдера.

        Args:
            pool: Пул аккаунтов
            db: Менеджер БД
            logger: Логгер
            price_manager: Менеджер цен REST API (опционально)
        """
        self.pool = pool
        self.db = db
        self.logger = logger or setup_logger()
        self.price_manager = price_manager
        
        # Менеджер лимитов рынков (min_qty, min_qty_tick из БД)
        self.limits_manager = get_limits_manager()

        # Кэши клиентов
        self._clients: Dict[str, VariationalClient] = {}

        # Активные позиции
        self.active_positions: Dict[str, OpenPosition] = {}

        # Статистика
        self.stats = {
            'total_orders': 0,
            'successful_orders': 0,
            'failed_orders': 0,
            'total_batches': 0,
            'total_pnl': Decimal('0')
        }

    async def get_client(self, account: PooledAccount) -> VariationalClient:
        """Получить или создать клиент для аккаунта"""
        if account.name not in self._clients:
            client = await self.pool.create_client(account)
            self._clients[account.name] = client

        client = self._clients[account.name]

        if not client.is_authenticated:
            self.logger.info(
                f"Authenticating account before trade | {account.name}"
            )

            login_success = await client.login(
                cf_clearance=account.cf_clearance,
                cf_user_agent=account.cf_user_agent
            )
            if not login_success:
                raise Exception(f"Authentication failed for {account.name}")

            creds = client.get_credentials()
            account.jwt_token = creds.get("jwt_token")
            account.cf_clearance = creds.get("cf_clearance")
            account.cf_user_agent = creds.get("cf_user_agent")

            jwt_expires_at = creds.get("jwt_expires_at")
            if jwt_expires_at:
                try:
                    account.jwt_expires_at = datetime.fromisoformat(jwt_expires_at)
                except ValueError:
                    account.jwt_expires_at = None

            try:
                self.db.save_account(
                    name=account.name,
                    eth_address=account.eth_address,
                    eth_private_key=account.eth_private_key,
                    proxy=account.proxy,
                    jwt_token=creds.get("jwt_token"),
                    jwt_expires_at=creds.get("jwt_expires_at"),
                    session_id=creds.get("session_id"),
                    cf_clearance=creds.get("cf_clearance"),
                    cf_clearance_expires_at=creds.get("cf_clearance_expires_at"),
                    cfbm_cookie=creds.get("cfbm_cookie"),
                    cfbm_expires_at=creds.get("cfbm_expires_at"),
                    cfuvid_cookie=creds.get("cfuvid_cookie"),
                    cf_user_agent=creds.get("cf_user_agent"),
                    is_registered=1
                )
            except Exception as db_error:
                self.logger.warning(
                    f"Failed to persist refreshed credentials for {account.name}: {db_error}"
                )

        return client

    async def close_client(self, account_name: str):
        """Закрыть клиент"""
        if account_name in self._clients:
            await self._clients[account_name].close()
            del self._clients[account_name]

    def create_batch(
        self,
        accounts: Optional[List[PooledAccount]] = None,
        market: Optional[str] = None
    ) -> Optional[AccountBatch]:
        """
        Создать пачку аккаунтов для торговли.

        Args:
            accounts: Список аккаунтов (если None - выбираем из пула)
            market: Рынок (если None - случайный)

        Returns:
            Пачка аккаунтов или None
        """
        # Определяем размер пачки
        min_size, max_size = TRADING_SETTINGS['batch_size_range']
        batch_size = random.randint(min_size, max_size)

        # Получаем аккаунты если не переданы
        if accounts is None:
            accounts = self.pool.acquire_batch(
                count=batch_size,
                require_valid_jwt=False,
                exclude_with_positions=True
            )

        if len(accounts) < min_size:
            if len(accounts) < 2:
                self.logger.warning(
                    f"Not enough accounts for batch | "
                    f"required={min_size} | available={len(accounts)}"
                )
                # Освобождаем аккаунты
                self.pool.release_accounts(accounts, cooldown_seconds=0)
                return None

            self.logger.warning(
                f"Configured minimum batch size is {min_size}, "
                f"but only {len(accounts)} accounts are available. "
                f"Proceeding with a reduced batch."
            )

        # Случайное количество лонгов
        min_longs, max_longs = TRADING_SETTINGS['long_accounts_range']
        max_possible_longs = max(1, len(accounts) - 1)
        min_longs = min(min_longs, max_possible_longs)
        max_longs = min(max_longs, max_possible_longs)
        long_count = random.randint(
            min_longs,
            max_longs
        )

        # Перемешиваем и разделяем
        random.shuffle(accounts)
        longs = accounts[:long_count]
        shorts = accounts[long_count:]

        # Выбираем рынок
        if market is None:
            market = random.choice(TRADING_SETTINGS['markets'])

        batch = AccountBatch(
            long_accounts=longs,
            short_accounts=shorts,
            market=market,
            created_at=datetime.now()
        )

        self.stats['total_batches'] += 1

        self.logger.info(
            f"Created batch | market={market} | "
            f"accounts={batch.total_accounts} | "
            f"longs={batch.long_count} | shorts={batch.short_count}"
        )

        return batch

    async def trade_batch(self, batch: AccountBatch):
        """
        Выполнить полный цикл торговли пачкой.

        Args:
            batch: Пачка для торговли
        """
        self.logger.info("")
        self.logger.info("=" * 60)
        self.logger.info(
            f"Starting batch trade | market={batch.market} | "
            f"accounts={batch.total_accounts}"
        )
        self.logger.info("=" * 60)

        try:
            # 1. Открываем позиции
            opened_positions = await self._open_positions(batch)

            if not opened_positions:
                self.logger.error("No positions were opened")
                return

            # 2. Проверяем стоп-лоссы — если какие-то не были размещены при открытии, ставим сейчас
            stop_loss_enabled = TRADING_SETTINGS.get('stop_loss_enabled', False)
            if stop_loss_enabled:
                positions_without_sl = [p for p in opened_positions if not p.stop_loss_rfq_id]
                if positions_without_sl:
                    self.logger.info(f"Placing missing stop-losses for {len(positions_without_sl)} positions...")
                    await self._place_stop_loss_orders(positions_without_sl)

            # 3. Мониторим позиции
            await self._monitor_positions(batch, opened_positions)

        except Exception as e:
            self.logger.error(f"Batch trade error: {e}")

        finally:
            # Освобождаем аккаунты
            cooldown_range = TRADING_SETTINGS.get('account_cooldown_range', [60, 150])
            cooldown = random.randint(cooldown_range[0], cooldown_range[1])
            self.pool.release_accounts(batch.all_accounts, cooldown_seconds=cooldown)

            # Закрываем клиенты
            for acc in batch.all_accounts:
                await self.close_client(acc.name)

    async def _open_positions(
        self,
        batch: AccountBatch
    ) -> List[OpenPosition]:
        """
        Открыть позиции для всех аккаунтов в пачке.

        Args:
            batch: Пачка аккаунтов

        Returns:
            Список открытых позиций
        """
        # Определяем общий размер пачки в USD
        min_size, max_size = TRADING_SETTINGS['batch_size_usd']
        total_batch_size = Decimal(str(random.uniform(min_size, max_size)))

        # Половину делят лонги, половину - шорты
        long_total_usd = total_batch_size / Decimal('2')
        short_total_usd = total_batch_size / Decimal('2')

        # Рандомизация размеров (анти-сибил)
        variation = tuple(TRADING_SETTINGS.get('order_size_variation', [0.1, 0.4]))

        long_sizes = distribute_amount_randomly(
            long_total_usd,
            len(batch.long_accounts),
            variation
        )
        short_sizes = distribute_amount_randomly(
            short_total_usd,
            len(batch.short_accounts),
            variation
        )

        # Логируем размеры
        self.logger.info("")
        self.logger.info("+" + "-" * 50 + "+")
        self.logger.info(f"|  POSITION SIZES{' ' * 33}|")
        self.logger.info("+" + "-" * 50 + "+")
        self.logger.info(f"|  Total batch size:  ${total_batch_size:>10.2f}{' ' * 16}|")
        self.logger.info(f"|  ├─ Longs total:    ${long_total_usd:>10.2f}{' ' * 16}|")
        self.logger.info(f"|  └─ Shorts total:   ${short_total_usd:>10.2f}{' ' * 16}|")
        self.logger.info("+" + "-" * 50 + "+")

        # Формируем задачи для открытия
        tasks = []
        order_params = []

        for i, account in enumerate(batch.long_accounts):
            order_params.append({
                'account': account,
                'side': 'buy',  # buy = open long
                'size_usd': long_sizes[i]
            })

        for i, account in enumerate(batch.short_accounts):
            order_params.append({
                'account': account,
                'side': 'sell',  # sell = open short
                'size_usd': short_sizes[i]
            })

        # Запускаем ордера ПАРАЛЛЕЛЬНО с задержкой between_orders между запусками
        tasks = []

        for idx, params in enumerate(order_params):
            # Создаём task для открытия позиции
            task = asyncio.create_task(
                self._open_single_position(
                    account=params['account'],
                    market=batch.market,
                    side=params['side'],
                    size_usd=params['size_usd']
                )
            )
            tasks.append(task)

            # Задержка между ЗАПУСКОМ ордеров (не ждём исполнения)
            if idx < len(order_params) - 1:
                delay_range = DELAYS.get('between_orders', [1, 3])
                delay = random.uniform(delay_range[0], delay_range[1])
                self.logger.debug(f"Delay before next order: {delay:.1f}s")
                await asyncio.sleep(delay)

        # Небольшая задержка чтобы успели отправиться все логи о размещении ордеров
        await asyncio.sleep(2)

        # Теперь ждём завершения всех tasks
        self.logger.info(f"All {len(tasks)} orders started, waiting for execution...")

        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Подсчитываем результаты
        opened_positions = []
        for result in results:
            if isinstance(result, Exception):
                self.logger.error(f"Error opening position: {result}")
                self.stats['failed_orders'] += 1
            elif result is not None:
                opened_positions.append(result)
                self.stats['successful_orders'] += 1
            else:
                self.stats['failed_orders'] += 1
            
            self.stats['total_orders'] += 1

        self.logger.info(
            f"\n{'─'*60}\n"
            f"OPENED: {len(opened_positions)}/{len(order_params)} positions\n"
            f"{'─'*60}"
        )

        return opened_positions

    async def _open_single_position(
        self,
        account: PooledAccount,
        market: str,
        side: str,
        size_usd: Decimal
    ) -> Optional[OpenPosition]:
        """
        Открыть позицию для одного аккаунта.

        Поддерживает два режима:
        - MARKET: через get_quote → accept_quote (мгновенно)
        - LIMIT: через place_limit_order с retry логикой

        Args:
            account: Аккаунт
            market: Рынок (например "WLD")
            side: "buy" (long) или "sell" (short)
            size_usd: Размер в USD

        Returns:
            OpenPosition или None
        """
        order_type = TRADING_SETTINGS.get('order_type', 'MARKET').upper()

        if order_type == 'LIMIT':
            return await self._open_position_with_limit_retry(
                account=account,
                market=market,
                side=side,
                size_usd=size_usd
            )
        else:
            return await self._open_position_market(
                account=account,
                market=market,
                side=side,
                size_usd=size_usd
            )

    async def _resolve_order_status(
        self,
        client: VariationalClient,
        rfq_id: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        """Получить актуальный статус ордера по RFQ ID."""
        if not rfq_id:
            return None

        try:
            return await client.get_order_by_rfq_id(rfq_id)
        except Exception as e:
            self.logger.debug(f"Failed to resolve order status for {rfq_id}: {e}")
            return None

    def _extract_order_error(self, order_data: Optional[Dict[str, Any]]) -> Optional[str]:
        """Собрать понятное сообщение об отказе ордера."""
        if not order_data:
            return None

        status = order_data.get("status")
        clearing_status = order_data.get("clearing_status")
        failed_risk_checks = order_data.get("failed_risk_checks") or []

        parts = []
        if status:
            parts.append(f"status={status}")
        if clearing_status:
            parts.append(f"clearing_status={clearing_status}")

        risk_messages = [
            check.get("message")
            for check in failed_risk_checks
            if isinstance(check, dict) and check.get("message")
        ]
        if risk_messages:
            parts.append("; ".join(risk_messages))

        return " | ".join(parts) if parts else None

    async def _open_position_market(
        self,
        account: PooledAccount,
        market: str,
        side: str,
        size_usd: Decimal
    ) -> Optional[OpenPosition]:
        """
        Открыть позицию MARKET ордером (quote-based).

        Args:
            account: Аккаунт
            market: Рынок (например "WLD")
            side: "buy" (long) или "sell" (short)
            size_usd: Размер в USD

        Returns:
            OpenPosition или None
        """
        client = await self.get_client(account)

        try:
            # 1. Получаем min_qty_tick из предзагруженных лимитов (быстрее чем запрос)
            min_qty_tick_str = self.limits_manager.get_min_qty_tick(
                market, 
                side='bid' if side == 'buy' else 'ask'
            )
            
            if min_qty_tick_str:
                min_qty_tick = float(min_qty_tick_str)
                self.logger.debug(f"Market {market} | min_qty_tick={min_qty_tick} (cached)")
            else:
                # Fallback: получаем из котировки если нет в кэше
                self.logger.debug(f"Market {market} | No cached limits, fetching from API...")
                temp_quote = await client.get_indicative_quote(market, qty=1)
                qty_limits = temp_quote.get('qty_limits', {})
                side_limits = qty_limits.get('bid' if side == 'buy' else 'ask', {})
                min_qty_tick = float(side_limits.get('min_qty_tick', 0.1))
                self.logger.debug(f"Market {market} | min_qty_tick={min_qty_tick} (from API)")
            
            # 1.5. Получаем котировку для определения цены
            quote = await client.get_indicative_quote(market, qty=1)

            mark_price = float(quote.get('mark_price', 0))
            if mark_price <= 0:
                raise Exception(f"Invalid mark price: {mark_price}")
            
            self.logger.debug(f"Market {market} | mark_price={mark_price}")

            # 2. Рассчитываем размер в базовом активе
            size_base = float(size_usd) / mark_price
            
            # 2.5. Округляем до min_qty_tick из API (критично!)
            # API требует: qty × leg_ratio должно быть кратно min_qty_tick
            size_base = round_to_tick(size_base, tick_size=min_qty_tick)
            
            if size_base <= 0:
                raise Exception(f"Size too small after rounding: {size_base}")

            # 3. Получаем новую котировку с реальным размером
            quote = await client.get_indicative_quote(market, qty=size_base)
            quote_id = quote.get('quote_id')

            if not quote_id:
                raise Exception("No quote_id in response")

            # 4. Принимаем котировку
            result = await client.accept_quote(
                quote_id=quote_id,
                side=side,
                is_reduce_only=False
            )
            
            # API иногда возвращает list вместо dict - обрабатываем
            if isinstance(result, list):
                if len(result) > 0:
                    result = result[0]
                else:
                    raise Exception("Empty list response from accept_quote")

            rfq_id = result.get('rfq_id')
            order_data = await self._resolve_order_status(client, rfq_id)
            order_status = str((order_data or {}).get("status", "")).lower()

            if order_status and order_status != "filled":
                order_error = self._extract_order_error(order_data)
                raise Exception(order_error or f"Market order not filled | status={order_status}")

            # Определяем сторону позиции
            position_side = "long" if side == "buy" else "short"

            position = OpenPosition(
                account_name=account.name,
                market=market,
                side=position_side,
                size=size_base,
                size_usd=float(size_usd),
                entry_price=mark_price,
                opened_at=datetime.now(),
                rfq_id=rfq_id
            )

            # Сохраняем в пуле
            self.pool.set_position(account.name, {
                'market': market,
                'side': position_side,
                'size': size_base,
                'entry_price': mark_price
            })

            # Сохраняем в активных
            self.active_positions[account.name] = position

            self.logger.success(
                f"{account.name}: position opened - "
                f"{position_side.upper()} {market} "
                f"${float(size_usd):.2f} @ {mark_price:.4f}"
            )

            # Сразу ставим стоп-лосс после открытия позиции
            await self._place_single_stop_loss(position, client=client)

            return position

        except Exception as e:
            self.logger.error(
                f"{account.name}: failed to open position - "
                f"{market} {side} | {e}"
            )
            return None

    async def _open_position_with_limit_retry(
        self,
        account: PooledAccount,
        market: str,
        side: str,
        size_usd: Decimal
    ) -> Optional[OpenPosition]:
        """
        Открыть позицию LIMIT ордером с retry логикой (как в Extended-bot).

        Args:
            account: Аккаунт
            market: Рынок (например "WLD")
            side: "buy" (long) или "sell" (short)
            size_usd: Размер в USD

        Returns:
            OpenPosition или None
        """
        client = await self.get_client(account)
        max_retries = TRADING_SETTINGS.get('max_open_retries', 5)
        execution_timeout = TRADING_SETTINGS.get('order_execution_timeout', 100)
        check_interval = TRADING_SETTINGS.get('limit_order_check_interval', 2)

        for attempt in range(max_retries):
            try:
                # 1. Получаем котировку для определения цены и min_qty_tick
                quote = await client.get_indicative_quote(market, qty=1)
                
                mark_price = float(quote.get('mark_price', 0))
                if mark_price <= 0:
                    if attempt < max_retries - 1:
                        await asyncio.sleep(random.uniform(2, 5))
                    continue

                # Получаем bid/ask
                bid_price = float(quote.get('bid', mark_price * 0.999))
                ask_price = float(quote.get('ask', mark_price * 1.001))
                
                # Получаем min_qty_tick
                qty_limits = quote.get('qty_limits', {})
                side_limits = qty_limits.get('bid' if side == 'buy' else 'ask', {})
                min_qty_tick = float(side_limits.get('min_qty_tick', 0.1))

                # 2. Вычисляем цену лимитного ордера
                static_offset = float(TRADING_SETTINGS.get('limit_order_offset_percent', 0.0001))
                
                if TRADING_SETTINGS.get('use_adaptive_offset', True):
                    # Адаптивный offset = min(static, spread/3)
                    spread_percent = (ask_price - bid_price) / mark_price
                    adaptive_offset = min(static_offset, spread_percent / 3)
                else:
                    adaptive_offset = static_offset

                if side == 'buy':
                    # Покупка НИЖЕ bid (Maker)
                    limit_price = bid_price * (1 - adaptive_offset)
                else:
                    # Продажа ВЫШЕ ask (Maker)
                    limit_price = ask_price * (1 + adaptive_offset)

                # 3. Рассчитываем размер в базовом активе
                size_base = float(size_usd) / limit_price
                size_base = round_to_tick(size_base, tick_size=min_qty_tick)
                
                if size_base <= 0:
                    raise Exception(f"Size too small after rounding: {size_base}")

                self.logger.debug(
                    f"{account.name}: LIMIT order - "
                    f"{side.upper()} {market} {size_base:.6f} @ {limit_price:.4f}"
                )

                # 4. Размещаем лимитный ордер
                order = await client.place_limit_order(
                    underlying=market,
                    side=side,
                    qty=size_base,
                    limit_price=limit_price,
                    is_reduce_only=False,
                    account_name=account.name
                )

                order_id = order.get('order_id') or order.get('id', 'unknown')
                rfq_id = order.get('rfq_id') or order_id

                # 5. Ждем исполнения ордера
                position_opened = await self._wait_for_limit_order_execution(
                    account=account,
                    client=client,
                    market=market,
                    side=side,
                    rfq_id=rfq_id,
                    timeout=execution_timeout,
                    check_interval=check_interval
                )

                if position_opened:
                    # Позиция успешно открыта
                    position_side = "long" if side == "buy" else "short"
                    
                    position = OpenPosition(
                        account_name=account.name,
                        market=market,
                        side=position_side,
                        size=size_base,
                        size_usd=float(size_usd),
                        entry_price=limit_price,
                        opened_at=datetime.now(),
                        rfq_id=rfq_id
                    )

                    # Сохраняем в пуле
                    self.pool.set_position(account.name, {
                        'market': market,
                        'side': position_side,
                        'size': size_base,
                        'entry_price': limit_price
                    })

                    # Сохраняем в активных
                    self.active_positions[account.name] = position

                    self.logger.success(
                        f"{account.name}: LIMIT position opened - "
                        f"{position_side.upper()} {market} "
                        f"${float(size_usd):.2f} @ {limit_price:.4f}"
                    )

                    # Сразу ставим стоп-лосс после открытия позиции
                    await self._place_single_stop_loss(position, client=client)

                    return position
                else:
                    order_data = await self._resolve_order_status(client, rfq_id)
                    order_status = str((order_data or {}).get("status", "")).lower()
                    order_error = self._extract_order_error(order_data)

                    if order_status == "rejected":
                        raise Exception(order_error or "Limit order rejected")

                    # Ордер не исполнился - отменяем
                    self.logger.debug(
                        f"LIMIT order not filled in {execution_timeout}s, cancelling..."
                    )
                    try:
                        await client.cancel_all_orders()
                    except Exception:
                        pass

                    # Проверяем не открылась ли позиция во время отмены
                    await asyncio.sleep(2)
                    positions = await client.get_positions()
                    
                    for pos in positions:
                        pos_info = pos.get('position_info', {})
                        instrument = pos_info.get('instrument', {})
                        if instrument.get('underlying') == market:
                            qty = float(pos_info.get('qty', 0))
                            if qty != 0:
                                self.logger.success(
                                    f"{account.name}: position opened during cancel"
                                )
                                # Создаем OpenPosition
                                position_side = "long" if side == "buy" else "short"
                                entry_price = float(pos_info.get('avg_entry_price', limit_price))
                                
                                position = OpenPosition(
                                    account_name=account.name,
                                    market=market,
                                    side=position_side,
                                    size=abs(qty),
                                    size_usd=float(size_usd),
                                    entry_price=entry_price,
                                    opened_at=datetime.now()
                                )
                                
                                self.pool.set_position(account.name, {
                                    'market': market,
                                    'side': position_side,
                                    'size': abs(qty),
                                    'entry_price': entry_price
                                })
                                self.active_positions[account.name] = position

                                # Сразу ставим стоп-лосс
                                await self._place_single_stop_loss(position, client=client)

                                return position

                    if attempt < max_retries - 1:
                        self.logger.debug(
                            f"Retry {attempt + 2}/{max_retries}..."
                        )
                        await asyncio.sleep(3)

            except Exception as e:
                self.logger.error(
                    f"{account.name}: LIMIT order error (attempt {attempt + 1}) | {e}"
                )
                if attempt < max_retries - 1:
                    await asyncio.sleep(random.uniform(2, 5))

        self.logger.error(
            f"{account.name}: failed to open LIMIT position after {max_retries} attempts | {market}"
        )
        return None

    async def _wait_for_limit_order_execution(
        self,
        account: PooledAccount,
        client: VariationalClient,
        market: str,
        side: str,
        rfq_id: Optional[str],
        timeout: float,
        check_interval: float
    ) -> bool:
        """
        Ждать исполнения лимитного ордера.

        Args:
            account: Аккаунт
            client: Клиент
            market: Рынок
            side: "buy" или "sell"
            timeout: Таймаут в секундах
            check_interval: Интервал проверки

        Returns:
            True если позиция открылась
        """
        start_time = time.time()
        expected_side = "long" if side == "buy" else "short"

        self.logger.debug(
            f"Waiting for LIMIT order execution | {market} {side.upper()} | timeout={timeout}s"
        )

        while (time.time() - start_time) < timeout:
            try:
                order_data = await self._resolve_order_status(client, rfq_id)
                order_status = str((order_data or {}).get("status", "")).lower()
                if order_status == "filled":
                    elapsed = time.time() - start_time
                    self.logger.debug(
                        f"LIMIT order filled in {elapsed:.1f}s | {market}"
                    )
                    return True
                if order_status == "rejected":
                    order_error = self._extract_order_error(order_data)
                    self.logger.warning(
                        f"{account.name}: LIMIT order rejected | {order_error or rfq_id}"
                    )
                    return False
                if order_status == "cancelled":
                    return False

                positions = await client.get_positions()

                for pos in positions:
                    pos_info = pos.get('position_info', {})
                    instrument = pos_info.get('instrument', {})
                    
                    if instrument.get('underlying') == market:
                        qty = float(pos_info.get('qty', 0))
                        if abs(qty) > 0.000001:
                            elapsed = time.time() - start_time
                            self.logger.debug(
                                f"LIMIT order filled in {elapsed:.1f}s | {market}"
                            )
                            return True

                await asyncio.sleep(check_interval)

            except Exception as e:
                self.logger.warning(
                    f"Error checking position: {e}"
                )
                await asyncio.sleep(check_interval)

        return False

    # =========================================================================
    # Stop-Loss Logic
    # =========================================================================

    def _calculate_stop_loss_price(
        self,
        entry_price: float,
        side: str,
        stop_loss_pct: float,
        leverage: int = 1
    ) -> float:
        """
        Рассчитать цену триггера стоп-лосса с учётом плеча.

        PnL% считается от маржи (залога), а не от ноционала.
        С плечом N цена должна сдвинуться всего на (stop_loss_pct / leverage)%.

        Формула:
            price_move_pct = abs(stop_loss_pct) / leverage / 100

        Args:
            entry_price: Цена входа
            side: "long" или "short"
            stop_loss_pct: Процент PnL для стоп-лосса (отрицательное число, например -70)
            leverage: Плечо (например 50)

        Returns:
            Цена триггера стоп-лосса

        Примеры (leverage=50, SL -70%):
            price_move = 70/50 = 1.4%
            Long @ $2000: trigger = $2000 * (1 - 0.014) = $1972
            Short @ $2000: trigger = $2000 * (1 + 0.014) = $2028
        """
        # С плечом: движение цены = loss_pct / leverage
        price_move_fraction = abs(stop_loss_pct) / leverage / 100.0

        if side == "long":
            # Long: цена падает → убыток → триггер НИЖЕ entry
            trigger = entry_price * (1 - price_move_fraction)
        else:
            # Short: цена растёт → убыток → триггер ВЫШЕ entry
            trigger = entry_price * (1 + price_move_fraction)

        return round(trigger, 8)

    async def _place_single_stop_loss(
        self,
        position: OpenPosition,
        client = None
    ) -> bool:
        """
        Разместить стоп-лосс для одной позиции сразу после её открытия.

        Args:
            position: Открытая позиция
            client: Клиент (если уже есть, иначе создаётся)

        Returns:
            True если стоп-лосс успешно размещён
        """
        stop_loss_enabled = TRADING_SETTINGS.get('stop_loss_enabled', False)
        if not stop_loss_enabled:
            return False

        stop_loss_pct = TRADING_SETTINGS.get('stop_loss_pnl_percent', -70)
        leverage = TRADING_SETTINGS.get('leverage', {}).get(position.market, 20)

        try:
            if client is None:
                account = self.pool.get_account(position.account_name)
                if not account:
                    self.logger.warning(f"Account not found for SL: {position.account_name}")
                    return False
                client = await self.get_client(account)

            # Рассчитываем цену триггера с учётом плеча
            trigger_price = self._calculate_stop_loss_price(
                entry_price=position.entry_price,
                side=position.side,
                stop_loss_pct=stop_loss_pct,
                leverage=leverage
            )

            # Сторона для закрытия: sell закрывает long, buy закрывает short
            close_side = "sell" if position.side == "long" else "buy"

            # Размещаем стоп-лосс ордер (order_type=stop_loss, trigger по mark price)
            result = await client.place_stop_loss_order(
                underlying=position.market,
                side=close_side,
                qty=abs(position.size),
                trigger_price=trigger_price,
                is_reduce_only=True,
                is_auto_resize=True,
                use_mark_price=True,
                account_name=position.account_name
            )

            # Сохраняем rfq_id стоп-лосса
            sl_rfq_id = result.get('rfq_id') or result.get('stop_loss_rfq_id')
            position.stop_loss_rfq_id = sl_rfq_id
            position.stop_loss_price = trigger_price

            price_move_pct = abs(stop_loss_pct) / leverage
            self.logger.info(
                f"  SL placed | {position.account_name[:10]}... | "
                f"{position.side.upper()} {position.market} | "
                f"trigger=${trigger_price:.4f} | entry=${position.entry_price:.4f} | "
                f"leverage={leverage}x | price_move={price_move_pct:.2f}%"
            )
            return True

        except Exception as e:
            self.logger.error(
                f"  SL failed | {position.account_name[:10]}... | "
                f"Failed to place stop-loss: {e}"
            )
            return False

    async def _place_stop_loss_orders(
        self,
        positions: List[OpenPosition]
    ):
        """
        Разместить стоп-лосс ордера для всех позиций в пачке.
        Используется как fallback — основной путь через _place_single_stop_loss.

        Args:
            positions: Список открытых позиций
        """
        stop_loss_pct = TRADING_SETTINGS.get('stop_loss_pnl_percent', -70)

        self.logger.info("")
        self.logger.info("+" + "-" * 50 + "+")
        self.logger.info(f"|  РАЗМЕЩЕНИЕ СТОП-ЛОССОВ (SL: {stop_loss_pct}% PnL){' ' * (50 - 31 - len(str(stop_loss_pct)))}|")
        self.logger.info("+" + "-" * 50 + "+")

        delay_range = DELAYS.get('between_orders', [3, 5])
        placed_count = 0
        failed_count = 0

        for idx, position in enumerate(positions):
            # Пропускаем позиции у которых уже есть SL
            if position.stop_loss_rfq_id:
                placed_count += 1
                continue

            success = await self._place_single_stop_loss(position)
            if success:
                placed_count += 1
            else:
                failed_count += 1

            # Задержка между ордерами
            if idx < len(positions) - 1:
                delay = random.uniform(delay_range[0], delay_range[1])
                await asyncio.sleep(delay)

        self.logger.info("+" + "-" * 50 + "+")
        self.logger.info(
            f"|  SL placed: {placed_count}/{len(positions)} | "
            f"Failed: {failed_count}{' ' * max(0, 50 - 30 - len(str(placed_count)) - len(str(len(positions))) - len(str(failed_count)))}|"
        )
        self.logger.info("+" + "-" * 50 + "+")

    async def _cancel_stop_loss_orders(
        self,
        positions: List[OpenPosition]
    ):
        """
        Отменить стоп-лосс ордера для позиций.

        Args:
            positions: Список позиций со стоп-лоссами
        """
        for position in positions:
            if not position.stop_loss_rfq_id:
                continue

            try:
                account = self.pool.get_account(position.account_name)
                if not account:
                    continue

                client = await self.get_client(account)
                await client.cancel_order(position.stop_loss_rfq_id)
                self.logger.debug(
                    f"{position.account_name}: SL order cancelled | rfq_id={position.stop_loss_rfq_id[:8]}..."
                )
            except Exception as e:
                self.logger.debug(
                    f"{position.account_name}: Failed to cancel SL order (may already be triggered): {e}"
                )

    async def _check_stop_loss_triggered(
        self,
        positions: List[OpenPosition],
        positions_status: Dict[str, Dict[str, Any]]
    ) -> Optional[OpenPosition]:
        """
        Проверить, сработал ли стоп-лосс у какой-либо позиции.

        Стоп-лосс считается сработавшим если:
        - Позиция была в мониторинге, но API вернул данные без неё (closed_by_api=True)
        - ИЛИ qty позиции стал 0

        Args:
            positions: Список мониторимых позиций
            positions_status: Актуальные данные позиций из API

        Returns:
            OpenPosition которая была закрыта по стоп-лоссу, или None
        """
        for position in positions:
            if not position.stop_loss_rfq_id:
                continue

            status = positions_status.get(position.account_name)
            if status is None:
                # Could be API error or position genuinely closed
                # Check `closed_by_api` flag (set by _fetch_positions_status)
                continue

            # Проверяем флаг "позиция закрыта" (API успешно ответил, но позиции нет)
            if status.get('closed_by_api', False):
                self.logger.warning(
                    f"🛑 STOP-LOSS TRIGGERED | {position.account_name[:10]}... | "
                    f"{position.side.upper()} {position.market} | "
                    f"trigger=${position.stop_loss_price:.6f}"
                )
                return position

            # Проверяем qty == 0 (позиция закрыта)
            qty = float(status.get('qty', position.size))
            if abs(qty) < 0.000001:
                self.logger.warning(
                    f"🛑 STOP-LOSS TRIGGERED (qty=0) | {position.account_name[:10]}... | "
                    f"{position.side.upper()} {position.market}"
                )
                return position

        return None

    async def _handle_stop_loss_triggered(
        self,
        triggered_position: OpenPosition,
        remaining_positions: List[OpenPosition],
        reason: str = "stop_loss_triggered"
    ):
        """
        Обработать срабатывание стоп-лосса: закрыть ВСЕ оставшиеся позиции.

        Args:
            triggered_position: Позиция, которая была закрыта по стоп-лоссу
            remaining_positions: Все оставшиеся позиции пачки
            reason: Причина закрытия
        """
        self.logger.info("")
        self.logger.info("!" * 80)
        self.logger.warning(
            f"🛑 STOP-LOSS СРАБОТАЛ на {triggered_position.account_name[:10]}... | "
            f"{triggered_position.side.upper()} {triggered_position.market}"
        )
        self.logger.info(f"   Закрываем ВСЕ оставшиеся позиции пачки ({len(remaining_positions)} шт.)")
        self.logger.info("!" * 80)

        # 1. Обрабатываем позицию, закрытую по стоп-лоссу
        #    (она уже закрыта API, нужно только обновить данные)
        self._finalize_stopped_position(triggered_position)

        # 2. Отменяем стоп-лоссы оставшихся позиций
        other_positions = [p for p in remaining_positions if p.account_name != triggered_position.account_name]

        if other_positions:
            self.logger.info("Отменяем оставшиеся стоп-лосс ордера...")
            await self._cancel_stop_loss_orders(other_positions)

            # 3. Закрываем оставшиеся позиции лимитками
            self.logger.info(f"Закрываем {len(other_positions)} позиций лимитками...")
            await self._close_all_positions(other_positions, reason)

        self.logger.info("")
        self.logger.success("✅ Все позиции пачки закрыты после стоп-лосса")
        self.logger.info("!" * 80)

    def _finalize_stopped_position(self, position: OpenPosition):
        """
        Финализировать позицию, закрытую по стоп-лоссу.

        Args:
            position: Позиция, закрытая стоп-лоссом
        """
        # Рассчитываем примерный PnL на основе trigger price
        exit_price = position.stop_loss_price or position.entry_price
        if position.side == "long":
            pnl_percent = ((exit_price - position.entry_price) / position.entry_price) * 100
        else:
            pnl_percent = ((position.entry_price - exit_price) / position.entry_price) * 100

        pnl_usd = position.size_usd * (pnl_percent / 100)

        # Сохраняем в БД
        self.db.save_position(
            account_name=position.account_name,
            market=position.market,
            side=position.side,
            size=position.size,
            entry_price=position.entry_price,
            exit_price=exit_price,
            pnl=pnl_usd,
            close_reason="stop_loss"
        )

        # Обновляем пул и активные позиции
        self.pool.set_position(position.account_name, None)
        self.active_positions.pop(position.account_name, None)
        self.stats['total_pnl'] += Decimal(str(pnl_usd))

        # Лог
        pnl_indicator = "🔴"
        self.logger.info("")
        self.logger.info("─" * 70)
        self.logger.warning(
            f"🛑 СТОП-ЛОСС ЗАКРЫЛ ПОЗИЦИЮ | {position.account_name[:10]}..."
        )
        self.logger.info(
            f"   {position.side.upper()} {position.market} | Размер: {position.size:.4f}"
        )
        self.logger.info(
            f"   Вход: ${position.entry_price:.6f} → Выход: ${exit_price:.6f}"
        )
        self.logger.info(
            f"   {pnl_indicator} PnL: ${pnl_usd:+.4f} ({pnl_percent:+.2f}%)"
        )
        self.logger.info("─" * 70)

    # =========================================================================
    # Position Monitoring
    # =========================================================================

    async def _monitor_positions(
        self,
        batch: AccountBatch,
        positions: List[OpenPosition]
    ):
        """
        Мониторинг позиций до закрытия.
        Держим позиции фиксированное время из holding_time_range.
        Периодически проверяем их состояние через API /positions.

        Args:
            batch: Пачка аккаунтов
            positions: Список открытых позиций
        """
        if not positions:
            return

        # Генерируем случайное время удержания для этой пачки
        holding_time_min, holding_time_max = POSITION_MANAGEMENT.get('holding_time_range', [60, 200])
        hold_duration = random.randint(holding_time_min, holding_time_max)
        
        monitor_interval = POSITION_MANAGEMENT.get('monitor_interval_sec', 10)

        self.logger.info("")
        self.logger.info("=" * 80)
        self.logger.info(f"МОНИТОРИНГ ПОЗИЦИЙ: {len(positions)} шт.")
        self.logger.info(f"Время удержания: {hold_duration} сек | Интервал проверки: {monitor_interval} сек")
        self.logger.info("=" * 80)
        
        # Получаем актуальные данные позиций для отображения PnL
        positions_status = await self._fetch_positions_status(positions)
        
        # Показываем открытые позиции
        for i, pos in enumerate(positions, 1):
            # Базовая информация
            info_str = (
                f"  #{i} | {pos.account_name[:10]}... | {pos.side.upper()} {pos.market} | "
                f"size={pos.size:.4f} @ ${pos.entry_price:.6f}"
            )
            
            # Добавляем PnL если данные доступны
            status = positions_status.get(pos.account_name)
            if status:
                mark_price = status.get('mark_price', 0.0)
                upnl = status.get('unrealized_pnl', 0.0)
                
                if mark_price and upnl is not None:
                    # Расчет процентов
                    pnl_pct = 0.0
                    if pos.size_usd > 0:
                        pnl_pct = (upnl / pos.size_usd) * 100
                    
                    price_change_pct = 0.0
                    if pos.entry_price > 0:
                        price_change_pct = ((mark_price - pos.entry_price) / pos.entry_price) * 100
                    
                    pnl_indicator = "🟢" if upnl >= 0 else "🔴"
                    info_str += f" | {pnl_indicator} PnL: ${upnl:+.4f} ({pnl_pct:+.2f}%)"
            
            # Добавляем инфо о стоп-лоссе
            if pos.stop_loss_price:
                info_str += f" | SL: ${pos.stop_loss_price:.6f}"
            
            self.logger.info(info_str)
        
        self.logger.info("=" * 80)

        start_time = datetime.now()
        remaining_positions = positions.copy()
        
        # Счётчик последовательных ошибок для каждой позиции
        # Удаляем позицию только после 3+ последовательных неудач
        error_counts: Dict[str, int] = {pos.account_name: 0 for pos in positions}

        while remaining_positions:
            elapsed = (datetime.now() - start_time).total_seconds()

            # Проверяем, истекло ли время удержания
            if elapsed >= hold_duration:
                self.logger.info(
                    f"Hold time reached ({hold_duration}s), closing all {len(remaining_positions)} positions"
                )
                # Отменяем стоп-лоссы перед плановым закрытием
                stop_loss_active = (
                    TRADING_SETTINGS.get('order_type', 'MARKET').upper() == 'LIMIT'
                    and TRADING_SETTINGS.get('stop_loss_enabled', False)
                )
                if stop_loss_active:
                    await self._cancel_stop_loss_orders(remaining_positions)
                await self._close_all_positions(remaining_positions, "hold_time_reached")
                break

            # Получаем актуальное состояние позиций через API
            positions_status = await self._fetch_positions_status(remaining_positions)

            # === Проверка срабатывания стоп-лосса ===
            stop_loss_active = (
                TRADING_SETTINGS.get('order_type', 'MARKET').upper() == 'LIMIT'
                and TRADING_SETTINGS.get('stop_loss_enabled', False)
            )
            if stop_loss_active:
                triggered = await self._check_stop_loss_triggered(
                    remaining_positions, positions_status
                )
                if triggered:
                    # Стоп-лосс сработал → закрываем ВСЕ позиции
                    await self._handle_stop_loss_triggered(
                        triggered_position=triggered,
                        remaining_positions=remaining_positions
                    )
                    break

            # Флаг для вывода разделителей (только если есть логи для отображения)
            should_show_separator = False
            logs_to_display = []
            
            # Проверяем каждую позицию
            for position in list(remaining_positions):
                status = positions_status.get(position.account_name)
                
                if status is None:
                    # Увеличиваем счётчик ошибок
                    error_counts[position.account_name] = error_counts.get(position.account_name, 0) + 1
                    
                    # ВАЖНО: НЕ удаляем позицию из мониторинга при ошибках API!
                    # Позиция может быть открыта на бирже, но API не отвечает из-за таймаутов/Cloudflare
                    # Продолжаем мониторить и попытаемся закрыть при истечении hold_time
                    if error_counts[position.account_name] >= 3:
                        self.logger.warning(
                            f"{position.account_name}: Failed to fetch position {error_counts[position.account_name]} times "
                            f"({position.market}) - API timeout/error, but keeping in monitoring"
                        )
                    else:
                        self.logger.debug(
                            f"{position.account_name}: position check failed ({error_counts[position.account_name]}/3), retrying..."
                        )
                    continue
                else:
                    # Успешная проверка - сбрасываем счётчик ошибок
                    error_counts[position.account_name] = 0

                # Логируем текущее состояние
                if 'unrealized_pnl' in status and 'mark_price' in status:
                    upnl = float(status['unrealized_pnl'])
                    mark_price = float(status['mark_price'])
                    qty = float(status.get('qty', position.size))
                    entry_price = float(status.get('avg_entry_price', position.entry_price))
                    
                    # Процент изменения цены
                    price_change_pct = 0.0
                    if entry_price > 0:
                        price_change_pct = ((mark_price - entry_price) / entry_price) * 100
                    
                    # PnL в процентах от размера позиции
                    pnl_pct = 0.0
                    if position.size_usd > 0:
                        pnl_pct = (upnl / position.size_usd) * 100
                    
                    # Индикатор PnL
                    pnl_indicator = "🟢" if upnl >= 0 else "🔴"
                    
                    # Выводим только если DEBUG или раз в несколько итераций
                    elapsed_int = int(elapsed)
                    if self.logger.level == 'DEBUG' or elapsed_int % 30 == 0:
                        should_show_separator = True
                        log_msg = (
                            f"{position.account_name[:10]}... | {position.side.upper()} {position.market} | "
                            f"qty={abs(qty):.4f} | entry=${entry_price:.6f} mark=${mark_price:.6f} | "
                            f"{pnl_indicator} PnL: ${upnl:+.4f} ({pnl_pct:+.2f}%)"
                        )
                        logs_to_display.append(log_msg)
                    else:
                        self.logger.debug(
                            f"{position.account_name}: {position.side.upper()} {position.market} "
                            f"entry={entry_price:.4f} mark={mark_price:.4f} "
                            f"qty={qty:.4f} uPnL=${upnl:+.2f} ({elapsed:.0f}s)"
                        )
            
            # Выводим накопленные логи с разделителями
            if should_show_separator and logs_to_display:
                self.logger.info("=" * 80)
                for log_msg in logs_to_display:
                    self.logger.info(log_msg)
                self.logger.info("=" * 80)

            if remaining_positions:
                remaining_time = hold_duration - elapsed
                self.logger.debug(
                    f"Monitoring | active={len(remaining_positions)} | "
                    f"remaining_time={remaining_time:.0f}s"
                )
                await asyncio.sleep(monitor_interval)

        self.logger.success("All positions closed")

    async def _fetch_positions_status(
        self,
        positions: List[OpenPosition]
    ) -> Dict[str, Dict[str, Any]]:
        """
        Получить актуальное состояние позиций через API /positions.
        
        ОПТИМИЗАЦИЯ: Делаем по одному запросу на каждый аккаунт с rate limiting,
        вместо множественных запросов подряд.

        Args:
            positions: Список позиций для проверки

        Returns:
            Dict[account_name, position_data] - данные позиций из API
        """
        result = {}
        
        # Группируем позиции по аккаунтам (один запрос на аккаунт)
        positions_by_account: Dict[str, List[OpenPosition]] = {}
        for position in positions:
            if position.account_name not in positions_by_account:
                positions_by_account[position.account_name] = []
            positions_by_account[position.account_name].append(position)
        
        # Rate limiting: минимальная задержка между запросами
        # API limit: 10 req/10sec PER IP (не per account!)
        # ВАЖНО: Если аккаунты без прокси или с общим прокси - лимит общий на всех
        # Если у каждого свой прокси - можно делать параллельно (TODO: добавить параллелизм)
        # УВЕЛИЧЕНО с 1.0 до 2.0 из-за медленных прокси и частичных таймаутов
        MIN_REQUEST_DELAY = 2.0  # секунд между запросами (безопасно для медленных прокси)
        last_request_time = 0.0

        for account_name, account_positions in positions_by_account.items():
            account = self.pool.get_account(account_name)
            if not account:
                continue
            
            # Rate limiting: ждем если предыдущий запрос был слишком недавно
            elapsed = time.time() - last_request_time
            if elapsed < MIN_REQUEST_DELAY:
                wait_time = MIN_REQUEST_DELAY - elapsed
                self.logger.debug(f"Rate limiting: waiting {wait_time:.2f}s before next request")
                await asyncio.sleep(wait_time)

            # Retry логика для HTTP ошибок (таймауты, сетевые проблемы)
            max_retries = 2
            for attempt in range(max_retries):
                try:
                    client = await self.get_client(account)
                    
                    # Один запрос получает ВСЕ позиции аккаунта
                    api_positions = await client.get_positions()
                    last_request_time = time.time()

                    # Обрабатываем все позиции этого аккаунта
                    for position in account_positions:
                        # Ищем позицию для нужного инструмента
                        position_found = False
                        for pos_data in api_positions:
                            pos_info = pos_data.get('position_info', {})
                            instrument = pos_info.get('instrument', {})
                            
                            if instrument.get('underlying') == position.market:
                                position_found = True
                                # Извлекаем нужные данные
                                price_info = pos_data.get('price_info', {})
                                
                                # Конвертируем строковые значения из API в float
                                try:
                                    qty = float(pos_info.get('qty', 0))
                                except (ValueError, TypeError):
                                    qty = 0.0
                                
                                try:
                                    avg_entry_price = float(pos_info.get('avg_entry_price', 0))
                                except (ValueError, TypeError):
                                    avg_entry_price = 0.0
                                
                                try:
                                    unrealized_pnl = float(pos_data.get('upnl', 0))
                                except (ValueError, TypeError):
                                    unrealized_pnl = 0.0
                                
                                try:
                                    mark_price = float(price_info.get('price', 0))
                                except (ValueError, TypeError):
                                    mark_price = 0.0
                                
                                try:
                                    underlying_price = float(price_info.get('underlying_price', 0))
                                except (ValueError, TypeError):
                                    underlying_price = 0.0
                                
                                result[position.account_name] = {
                                    'qty': qty,
                                    'avg_entry_price': avg_entry_price,
                                    'unrealized_pnl': unrealized_pnl,
                                    'mark_price': mark_price,
                                    'underlying_price': underlying_price,
                                    'closed_by_api': (abs(qty) < 0.000001),
                                    'raw_data': pos_data
                                }
                                break
                        
                        # API успешно ответил, но позиция не найдена → закрыта
                        if not position_found:
                            result[position.account_name] = {
                                'closed_by_api': True,
                                'qty': 0.0,
                                'avg_entry_price': 0.0,
                                'unrealized_pnl': 0.0,
                                'mark_price': 0.0,
                                'underlying_price': 0.0,
                                'raw_data': None
                            }
                    
                    # Успех - выходим из retry цикла
                    break

                except Exception as e:
                    is_last_attempt = (attempt == max_retries - 1)
                    error_str = str(e).lower()
                    
                    # Логируем с разным уровнем в зависимости от типа ошибки
                    if 'timeout' in error_str or 'timed out' in error_str:
                        log_level = "debug"  # Таймауты ожидаемы, не спамим
                    else:
                        log_level = "warning"
                    
                    if is_last_attempt:
                        log_msg = f"{account_name}: failed to fetch position status after {max_retries} attempts | {e}"
                        if log_level == "warning":
                            self.logger.warning(log_msg)
                        else:
                            self.logger.debug(log_msg)
                    else:
                        self.logger.debug(
                            f"{account_name}: position check retry {attempt + 1}/{max_retries} | {e}"
                        )
                        await asyncio.sleep(2)  # Пауза перед повтором

        return result


    async def _close_all_positions(
        self,
        positions: List[OpenPosition],
        reason: str
    ):
        """Закрыть все позиции параллельно с задержкой between_orders между запусками.
        
        Задержка нужна чтобы не перегрузить API одновременными запросами,
        но tasks выполняются параллельно - не ждём завершения каждого ордера.
        """
        if not positions:
            return

        self.logger.info(f"Starting parallel close for {len(positions)} positions...")

        # Создаём tasks с задержкой between_orders между запусками
        tasks = []
        delay_range = DELAYS.get('between_orders', [3, 5])

        for idx, position in enumerate(positions):
            # Создаём task для закрытия позиции
            task = asyncio.create_task(self._close_single_position(position, reason))
            tasks.append(task)

            # Задержка между ЗАПУСКОМ ордеров (не ждём исполнения!)
            if idx < len(positions) - 1:
                delay = random.uniform(delay_range[0], delay_range[1])
                await asyncio.sleep(delay)

        # Небольшая задержка чтобы успели отправиться все логи о размещении ордеров
        await asyncio.sleep(1)

        # Теперь ждём завершения всех tasks
        self.logger.info(f"All {len(tasks)} close orders started, waiting for execution...")

        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Проверяем результаты
        success_count = 0
        for idx, result in enumerate(results):
            if isinstance(result, Exception):
                self.logger.error(f"Error closing position {positions[idx].account_name}: {result}")
            else:
                success_count += 1

        self.logger.info(f"Parallel close completed: {success_count}/{len(positions)} successful")

    async def _close_single_position(
        self,
        position: OpenPosition,
        reason: str
    ):
        """
        Закрыть одну позицию.
        
        Поддерживает MARKET и LIMIT режимы в зависимости от настройки order_type.
        """
        order_type = TRADING_SETTINGS.get('order_type', 'MARKET').upper()

        if order_type == 'LIMIT':
            await self._close_position_with_limit_retry(position, reason)
        else:
            await self._close_position_market(position, reason)

    async def _close_position_market(
        self,
        position: OpenPosition,
        reason: str
    ):
        """Закрыть позицию MARKET ордером (quote-based)"""
        account = self.pool.get_account(position.account_name)
        if not account:
            self.logger.warning(f"Account not found: {position.account_name}")
            return

        client = await self.get_client(account)

        try:
            # Получаем текущую позицию из API для актуальной информации
            current_position_data = None
            position_qty = position.size  # По умолчанию используем локальные данные
            
            try:
                api_positions = await client.get_positions()
                
                for pos_data in api_positions:
                    pos_info = pos_data.get('position_info', {})
                    instrument = pos_info.get('instrument', {})
                    
                    if instrument.get('underlying') == position.market:
                        current_position_data = pos_data
                        position_qty = float(pos_info.get('qty', position.size))
                        break
                
                # Если позиция уже закрыта - это успех!
                if not current_position_data or abs(position_qty) < 0.000001:
                    self.logger.success(
                        f"{position.account_name}: Position already closed (MARKET close check)"
                    )
                    self.pool.set_position(position.account_name, None)
                    self.active_positions.pop(position.account_name, None)
                    return
                    
            except Exception as fetch_error:
                # Не удалось получить позиции - продолжаем с локальными данными
                self.logger.warning(
                    f"{position.account_name}: Failed to fetch position before MARKET close, "
                    f"using local data | {fetch_error}"
                )

            # Для закрытия: buy закрывает short, sell закрывает long
            close_side = "sell" if position.side == "long" else "buy"

            # Получаем котировку для закрытия
            quote = await client.get_indicative_quote(
                position.market,
                qty=abs(position_qty)  # Используем abs() для SHORT позиций
            )

            quote_id = quote.get('quote_id')
            if not quote_id:
                raise Exception("No quote_id for close")

            # Закрываем (reduce_only=True)
            try:
                await client.accept_quote(
                    quote_id=quote_id,
                    side=close_side,
                    is_reduce_only=True
                )
            except Exception as accept_error:
                error_msg = str(accept_error).lower()
                # Если ошибка говорит о том, что позиции нет - это успех!
                if any(phrase in error_msg for phrase in ['no position', 'position not found', 'no open position']):
                    self.logger.success(
                        f"{position.account_name}: Position already closed (detected during MARKET execution)"
                    )
                    self.pool.set_position(position.account_name, None)
                    self.active_positions.pop(position.account_name, None)
                    return
                # Иначе пробрасываем ошибку дальше
                raise

            # Рассчитываем PnL из данных API (если доступны)
            if current_position_data:
                upnl = float(current_position_data.get('upnl', 0))
                price_info = current_position_data.get('price_info', {})
                exit_price = float(price_info.get('price', position.entry_price))
                
                pnl_usd = upnl
                pnl_percent = (upnl / position.size_usd) * 100 if position.size_usd > 0 else 0
            else:
                # Fallback - используем mark_price из котировки
                exit_price = float(quote.get('mark_price', position.entry_price))
                if position.side == "long":
                    pnl_percent = ((exit_price - position.entry_price) / position.entry_price) * 100
                else:
                    pnl_percent = ((position.entry_price - exit_price) / position.entry_price) * 100
                
                pnl_usd = position.size_usd * (pnl_percent / 100)

            # Сохраняем в БД
            self.db.save_position(
                account_name=position.account_name,
                market=position.market,
                side=position.side,
                size=position.size,
                entry_price=position.entry_price,
                exit_price=exit_price,
                pnl=pnl_usd,
                close_reason=reason
            )

            # Обновляем пул
            self.pool.set_position(position.account_name, None)

            # Убираем из активных
            self.active_positions.pop(position.account_name, None)

            self.stats['total_pnl'] += Decimal(str(pnl_usd))

            # Красивый вывод закрытия
            pnl_indicator = "🟢" if pnl_usd >= 0 else "🔴"
            self.logger.info("")
            self.logger.info("─" * 70)
            self.logger.success(
                f"✅ ПОЗИЦИЯ ЗАКРЫТА | {position.account_name[:10]}..."
            )
            self.logger.info(
                f"   {position.side.upper()} {position.market} | Размер: {position.size:.4f}"
            )
            self.logger.info(
                f"   Вход: ${position.entry_price:.6f} → Выход: ${exit_price:.6f}"
            )
            self.logger.info(
                f"   {pnl_indicator} PnL: ${pnl_usd:+.4f} ({pnl_percent:+.2f}%)"
            )
            self.logger.info(f"   Причина: {reason}")
            self.logger.info("─" * 70)

        except Exception as e:
            self.logger.error(
                f"{position.account_name}: failed to close position | {e}"
            )

    async def _close_position_with_limit_retry(
        self,
        position: OpenPosition,
        reason: str
    ):
        """
        Закрыть позицию LIMIT ордером с retry логикой (как в Extended-bot).

        Args:
            position: Позиция для закрытия
            reason: Причина закрытия
        """
        account = self.pool.get_account(position.account_name)
        if not account:
            self.logger.warning(f"Account not found: {position.account_name}")
            return

        client = await self.get_client(account)
        max_retries = TRADING_SETTINGS.get('max_close_retries', 5)
        close_timeout = TRADING_SETTINGS.get('position_close_timeout', 100)
        check_interval = TRADING_SETTINGS.get('limit_order_check_interval', 2)

        # Храним данные позиции для расчета PnL
        current_position_data = None

        for attempt in range(max_retries):
            try:
                # Проверяем существование позиции перед попыткой
                current_qty = 0
                position_exists = False
                
                try:
                    api_positions = await client.get_positions()
                    
                    # ДЕТАЛЬНОЕ ЛОГИРОВАНИЕ для диагностики
                    self.logger.debug(
                        f"{position.account_name}: API returned {len(api_positions)} positions, "
                        f"looking for {position.market}"
                    )
                    
                    for pos_data in api_positions:
                        pos_info = pos_data.get('position_info', {})
                        instrument = pos_info.get('instrument', {})
                        underlying = instrument.get('underlying')
                        
                        self.logger.debug(
                            f"{position.account_name}: Found position for {underlying}, "
                            f"qty={pos_info.get('qty', 0)}"
                        )
                        
                        if underlying == position.market:
                            current_qty = float(pos_info.get('qty', 0))
                            if current_qty != 0:  # Позиция может быть LONG (qty > 0) или SHORT (qty < 0)
                                position_exists = True
                                current_position_data = pos_data  # Обновляем данные
                            else:
                                self.logger.debug(
                                    f"{position.account_name}: Position found but qty={current_qty} == 0"
                                )
                            break
                    
                    if not position_exists:
                        # ВНИМАНИЕ: Может быть ложное срабатывание!
                        # Логируем все позиции для диагностики
                        all_markets = [
                            pos.get('position_info', {}).get('instrument', {}).get('underlying', 'UNKNOWN')
                            for pos in api_positions
                        ]
                        self.logger.warning(
                            f"{position.account_name}: Position for {position.market} NOT FOUND in API response. "
                            f"API returned positions for: {all_markets}. "
                            f"This might be a false positive - will retry on next attempt"
                        )
                        
                        # НЕ ВЫХОДИМ сразу! Даём шанс повторить попытку
                        # Только если это последняя попытка - выходим
                        if attempt >= max_retries - 1:
                            self.logger.error(
                                f"{position.account_name}: Position still not found after {max_retries} attempts, "
                                f"assuming closed"
                            )
                            # Чистим данные
                            self.pool.set_position(position.account_name, None)
                            self.active_positions.pop(position.account_name, None)
                            return
                        else:
                            # Пропускаем эту попытку, продолжаем retry loop
                            self.logger.debug(f"{position.account_name}: Retrying in 3 seconds...")
                            await asyncio.sleep(3)
                            continue
                        
                except Exception as fetch_error:
                    # Не удалось получить позиции - НЕ ВЫХОДИМ, пробуем закрыть в любом случае
                    self.logger.warning(
                        f"{position.account_name}: Failed to fetch positions (attempt {attempt + 1}), "
                        f"will try to close anyway | {fetch_error}"
                    )
                    # Используем размер из локальных данных
                    current_qty = position.size
                    position_exists = True  # Предполагаем что позиция открыта
                
                self.logger.info(
                    f"{position.account_name}: LIMIT close attempt {attempt + 1}/{max_retries} ({position.market})"
                )

                # Получаем котировку для bid/ask
                quote = await client.get_indicative_quote(position.market, qty=1)
                mark_price = float(quote.get('mark_price', position.entry_price))
                bid_price = float(quote.get('bid', mark_price * 0.999))
                ask_price = float(quote.get('ask', mark_price * 1.001))

                # Направление для закрытия
                close_side = "sell" if position.side == "long" else "buy"

                # Вычисляем цену
                static_offset = float(TRADING_SETTINGS.get('limit_order_offset_percent', 0.0001))
                
                if TRADING_SETTINGS.get('use_adaptive_offset', True):
                    spread_percent = (ask_price - bid_price) / mark_price if mark_price > 0 else 0
                    adaptive_offset = min(static_offset, spread_percent / 3)
                else:
                    adaptive_offset = static_offset

                if close_side == 'buy':
                    # Покупка НИЖЕ bid (закрытие short)
                    limit_price = bid_price * (1 - adaptive_offset)
                else:
                    # Продажа ВЫШЕ ask (закрытие long)
                    limit_price = ask_price * (1 + adaptive_offset)

                # Размещаем лимитный ордер на закрытие
                try:
                    order = await client.place_limit_order(
                        underlying=position.market,
                        side=close_side,
                        qty=abs(current_qty),  # Используем abs() для SHORT позиций (qty отрицательное)
                        limit_price=limit_price,
                        is_reduce_only=True,
                        account_name=account.name
                    )
                except Exception as order_error:
                    error_msg = str(order_error).lower()
                    # Если ошибка говорит о том, что позиции нет - это успех!
                    if any(phrase in error_msg for phrase in ['no position', 'position not found', 'no open position']):
                        self.logger.success(
                            f"{position.account_name}: Position already closed (detected during order placement)"
                        )
                        self.pool.set_position(position.account_name, None)
                        self.active_positions.pop(position.account_name, None)
                        return
                    # Иначе пробрасываем ошибку дальше
                    raise

                # Ждем исполнения с неблокирующими проверками
                position_closed = await self._wait_for_limit_close(
                    client=client,
                    position=position,
                    limit_price=limit_price,
                    current_position_data=current_position_data,
                    reason=reason,
                    close_timeout=close_timeout,
                    check_interval=check_interval
                )

                if position_closed:
                    return

                # Таймаут - отменяем ордер и пробуем снова
                self.logger.debug(f"{position.account_name}: LIMIT close timeout, retrying...")
                try:
                    await client.cancel_all_orders()
                except Exception:
                    pass

                if attempt < max_retries - 1:
                    await asyncio.sleep(3)

            except Exception as e:
                # Timeout ошибки в DEBUG, остальные в ERROR
                error_str = str(e).lower()
                is_timeout = 'timeout' in error_str or 'timed out' in error_str
                
                if is_timeout:
                    self.logger.debug(
                        f"{position.account_name}: LIMIT close timeout (attempt {attempt + 1}) | {e}"
                    )
                else:
                    self.logger.error(
                        f"{position.account_name}: LIMIT close error (attempt {attempt + 1}) | {e}"
                    )
                
                if attempt < max_retries - 1:
                    await asyncio.sleep(random.uniform(2, 5))

        # Финальная проверка перед MARKET fallback
        try:
            api_positions = await client.get_positions()
            for pos_data in api_positions:
                pos_info = pos_data.get('position_info', {})
                instrument = pos_info.get('instrument', {})
                
                if instrument.get('underlying') == position.market:
                    qty = float(pos_info.get('qty', 0))
                    if qty <= 0:
                        self.logger.info(
                            f"{position.account_name}: position closed before MARKET fallback"
                        )
                        self.pool.set_position(position.account_name, None)
                        self.active_positions.pop(position.account_name, None)
                        return
        except Exception as e:
            self.logger.warning(f"{position.account_name}: Error checking position before MARKET fallback: {e}")

        # Если LIMIT не сработал, пробуем MARKET
        self.logger.warning(
            f"{position.account_name}: LIMIT close failed after {max_retries} attempts, falling back to MARKET"
        )
        await self._close_position_market(position, reason)

    async def _wait_for_limit_close(
        self,
        client,
        position: OpenPosition,
        limit_price: float,
        current_position_data: Dict[str, Any],
        reason: str,
        close_timeout: int,
        check_interval: int
    ) -> bool:
        """
        Ожидает закрытия позиции по лимитному ордеру.
        
        Returns:
            True если позиция закрыта успешно, False при таймауте
        """
        start_time = time.time()

        while (time.time() - start_time) < close_timeout:
            try:
                positions = await client.get_positions()
                position_exists = False

                for pos in positions:
                    pos_info = pos.get('position_info', {})
                    instrument = pos_info.get('instrument', {})
                    
                    if instrument.get('underlying') == position.market:
                        qty = float(pos_info.get('qty', 0))
                        if abs(qty) > 0.000001:
                            position_exists = True
                        break

                if not position_exists:
                    # Позиция закрыта!
                    # Рассчитываем PnL
                    if current_position_data:
                        upnl = float(current_position_data.get('upnl', 0))
                        price_info = current_position_data.get('price_info', {})
                        exit_price = float(price_info.get('price', limit_price))
                        pnl_usd = upnl
                        pnl_percent = (upnl / position.size_usd) * 100 if position.size_usd > 0 else 0
                    else:
                        exit_price = limit_price
                        if position.side == "long":
                            pnl_percent = ((exit_price - position.entry_price) / position.entry_price) * 100
                        else:
                            pnl_percent = ((position.entry_price - exit_price) / position.entry_price) * 100
                        pnl_usd = position.size_usd * (pnl_percent / 100)

                    # Сохраняем в БД
                    self.db.save_position(
                        account_name=position.account_name,
                        market=position.market,
                        side=position.side,
                        size=position.size,
                        entry_price=position.entry_price,
                        exit_price=exit_price,
                        pnl=pnl_usd,
                        close_reason=reason
                    )

                    self.pool.set_position(position.account_name, None)
                    self.active_positions.pop(position.account_name, None)
                    self.stats['total_pnl'] += Decimal(str(pnl_usd))

                    # Красивый вывод закрытия LIMIT позиции
                    pnl_indicator = "🟢" if pnl_usd >= 0 else "🔴"
                    self.logger.info("")
                    self.logger.info("─" * 70)
                    self.logger.success(
                        f"✅ LIMIT ПОЗИЦИЯ ЗАКРЫТА | {position.account_name[:10]}..."
                    )
                    self.logger.info(
                        f"   {position.side.upper()} {position.market} | Размер: {position.size:.4f}"
                    )
                    self.logger.info(
                        f"   Вход: ${position.entry_price:.6f} → Выход: ${exit_price:.6f}"
                    )
                    self.logger.info(
                        f"   {pnl_indicator} PnL: ${pnl_usd:+.4f} ({pnl_percent:+.2f}%)"
                    )
                    self.logger.info(f"   Причина: {reason}")
                    self.logger.info("─" * 70)
                    return True

                await asyncio.sleep(check_interval)

            except Exception as e:
                self.logger.warning(f"{position.account_name}: Error checking position: {e}")
                await asyncio.sleep(check_interval)

        # Таймаут
        return False

    async def emergency_close_all(self):
        """Аварийное закрытие всех позиций (Ctrl+C)"""
        self.logger.info("")
        self.logger.info("=" * 80)
        self.logger.warning("⚠️  АВАРИЙНОЕ ЗАКРЫТИЕ ВСЕХ ПОЗИЦИЙ")
        self.logger.info("=" * 80)

        positions = list(self.active_positions.values())
        if not positions:
            self.logger.info("Нет активных позиций для закрытия")
            return

        self.logger.info(f"Найдено активных позиций: {len(positions)}")
        self.logger.info("")
        
        # Показываем что будем закрывать
        for i, pos in enumerate(positions, 1):
            self.logger.info(
                f"  #{i} | {pos.account_name[:10]}... | {pos.side.upper()} {pos.market} | "
                f"qty={pos.size:.4f}"
            )

        self.logger.info("")
        self.logger.info("Начинаем закрытие...")

        # Отменяем стоп-лосс ордера перед закрытием
        sl_positions = [p for p in positions if p.stop_loss_rfq_id]
        if sl_positions:
            self.logger.info(f"Отменяем {len(sl_positions)} стоп-лосс ордеров...")
            await self._cancel_stop_loss_orders(sl_positions)

        for position in positions:
            try:
                await self._close_single_position(
                    position,
                    reason="emergency_close"
                )
            except Exception as e:
                self.logger.error(
                    f"Ошибка закрытия позиции {position.account_name[:10]}...: {e}"
                )

        self.logger.info("")
        self.logger.success("✅ Аварийное закрытие завершено")
        self.logger.info("=" * 80)

    def get_statistics(self) -> Dict[str, Any]:
        """Получить статистику торговли"""
        return {
            'total_orders': self.stats['total_orders'],
            'successful_orders': self.stats['successful_orders'],
            'failed_orders': self.stats['failed_orders'],
            'success_rate': (
                self.stats['successful_orders'] / self.stats['total_orders'] * 100
                if self.stats['total_orders'] > 0 else 0
            ),
            'total_batches': self.stats['total_batches'],
            'total_pnl': float(self.stats['total_pnl']),
            'active_positions': len(self.active_positions)
        }
