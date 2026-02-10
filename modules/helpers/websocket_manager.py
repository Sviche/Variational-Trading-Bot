"""
WebSocket Manager - Управление WebSocket соединениями для real-time данных

Используется для:
- Получение цен в реальном времени для лимитных ордеров
- Подписка на обновления позиций
- Мониторинг рыночных событий
"""

import asyncio
import json
from typing import Optional, Dict, Any, List, Callable, Set
from datetime import datetime
import aiohttp

from modules.core.logger import setup_logger
from modules.core.constants import WS_URL


class WebSocketManager:
    """
    Менеджер WebSocket соединений для Variational.

    Features:
    - Автоматическое переподключение при разрыве
    - Подписка на несколько рынков
    - Callback для обработки обновлений цен
    - Heartbeat для поддержания соединения

    Usage:
        ws_manager = WebSocketManager()
        ws_manager.subscribe_market("WLD", callback=on_price_update)
        await ws_manager.connect()
    """

    def __init__(
        self,
        ws_url: str = WS_URL,
        logger=None,
        reconnect_delay: float = 10.0,
        max_reconnect_delay: float = 120.0,
        heartbeat_interval: float = 30.0,
        max_reconnect_attempts: int = 10
    ):
        """
        Инициализация WebSocket менеджера.

        Args:
            ws_url: URL WebSocket сервера
            logger: Логгер
            reconnect_delay: Начальная задержка перед переподключением (сек)
            max_reconnect_delay: Максимальная задержка (сек)
            heartbeat_interval: Интервал heartbeat (сек)
            max_reconnect_attempts: Макс. попыток переподключения
        """
        self.ws_url = ws_url
        self.logger = logger or setup_logger()
        self.reconnect_delay = reconnect_delay
        self.max_reconnect_delay = max_reconnect_delay
        self.heartbeat_interval = heartbeat_interval
        self.max_reconnect_attempts = max_reconnect_attempts

        # Состояние
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._running = False
        self._connected = False
        self._reconnect_count = 0

        # Подписки
        self._subscribed_markets: Set[str] = set()
        self._price_callbacks: Dict[str, List[Callable]] = {}
        self._position_callbacks: List[Callable] = []

        # Кэш последних цен
        self._prices: Dict[str, Dict[str, float]] = {}

        # Таски
        self._receive_task: Optional[asyncio.Task] = None
        self._heartbeat_task: Optional[asyncio.Task] = None

    @property
    def is_connected(self) -> bool:
        """Проверка подключения"""
        return self._connected and self._ws is not None and not self._ws.closed

    def get_price(self, market: str) -> Optional[Dict[str, float]]:
        """
        Получить последнюю цену рынка из кэша.

        Args:
            market: Название рынка (например, "WLD")

        Returns:
            Dict с bid, ask, mark_price или None
        """
        return self._prices.get(market.upper())

    def get_mark_price(self, market: str) -> Optional[float]:
        """Получить mark price рынка"""
        price_data = self.get_price(market)
        return price_data.get("mark_price") if price_data else None

    def subscribe_market(
        self,
        market: str,
        callback: Optional[Callable[[str, Dict[str, float]], None]] = None
    ):
        """
        Подписаться на обновления цены рынка.

        Args:
            market: Название рынка
            callback: Функция обратного вызова (market, price_data)
        """
        market = market.upper()
        self._subscribed_markets.add(market)

        if callback:
            if market not in self._price_callbacks:
                self._price_callbacks[market] = []
            self._price_callbacks[market].append(callback)

        self.logger.debug(f"Subscribed to market: {market}")

        # Если уже подключены - отправляем подписку
        if self.is_connected:
            asyncio.create_task(self._send_subscribe(market))

    def unsubscribe_market(self, market: str):
        """Отписаться от рынка"""
        market = market.upper()
        self._subscribed_markets.discard(market)
        self._price_callbacks.pop(market, None)

        if self.is_connected:
            asyncio.create_task(self._send_unsubscribe(market))

    def subscribe_positions(
        self,
        callback: Callable[[Dict[str, Any]], None]
    ):
        """Подписаться на обновления позиций"""
        self._position_callbacks.append(callback)

    async def connect(self):
        """Установить WebSocket соединение"""
        if self._running:
            return

        self._running = True
        self._reconnect_count = 0

        await self._connect_internal()

    async def _connect_internal(self):
        """Внутренний метод подключения с обработкой ошибок"""
        while self._running and self._reconnect_count < self.max_reconnect_attempts:
            try:
                self.logger.info(f"Connecting to WebSocket: {self.ws_url}")

                # Создаем сессию если нет
                if self._session is None or self._session.closed:
                    self._session = aiohttp.ClientSession()

                # Подключаемся
                self._ws = await self._session.ws_connect(
                    self.ws_url,
                    heartbeat=self.heartbeat_interval,
                    ssl=False
                )

                self._connected = True
                self._reconnect_count = 0

                self.logger.success("WebSocket connected")

                # Отправляем подписки
                for market in self._subscribed_markets:
                    await self._send_subscribe(market)

                # Запускаем обработчики
                self._receive_task = asyncio.create_task(self._receive_loop())
                self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

                # Ждем завершения receive loop
                await self._receive_task
                
                # Если receive_task завершился и мы все еще running - переподключаемся
                # Иначе выходим из цикла
                if not self._running:
                    break
                
                # Если получили 1006 (abnormal closure) - добавляем задержку
                if self._ws and self._ws.close_code == 1006:
                    delay = 5.0  # 5 секунд задержка при аномальном закрытии
                    self.logger.warning(f"Abnormal closure (1006) detected, waiting {delay}s before reconnect...")
                    await asyncio.sleep(delay)

            except asyncio.CancelledError:
                break
            except Exception as e:
                self._connected = False
                self._reconnect_count += 1

                # Проверяем на rate limiting (429)
                is_rate_limited = "429" in str(e) or "Too Many Requests" in str(e)
                
                self.logger.warning(
                    f"WebSocket connection failed | "
                    f"attempt={self._reconnect_count}/{self.max_reconnect_attempts} | "
                    f"error={e}"
                )

                if self._running and self._reconnect_count < self.max_reconnect_attempts:
                    # Экспоненциальная задержка: delay * 2^(attempt-1), но не больше max_delay
                    delay = min(
                        self.reconnect_delay * (2 ** (self._reconnect_count - 1)),
                        self.max_reconnect_delay
                    )
                    
                    # При rate limiting (429) увеличиваем задержку в 2 раза
                    if is_rate_limited:
                        delay = min(delay * 2, self.max_reconnect_delay)
                        self.logger.warning(f"Rate limited (429) - increasing delay to {delay:.1f}s")
                    
                    self.logger.info(f"Waiting {delay:.1f}s before reconnect...")
                    await asyncio.sleep(delay)

        if self._reconnect_count >= self.max_reconnect_attempts:
            self.logger.error("Max reconnect attempts reached")

    async def _receive_loop(self):
        """Цикл получения сообщений"""
        if self._ws is None:
            return
        
        close_reason = "unknown"
        close_code = None
            
        try:
            async for msg in self._ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await self._handle_message(msg.data)
                elif msg.type == aiohttp.WSMsgType.PING:
                    # Автоматически обрабатывается aiohttp, просто игнорируем
                    self.logger.debug("Received PING frame")
                elif msg.type == aiohttp.WSMsgType.PONG:
                    self.logger.debug("Received PONG frame")
                elif msg.type == aiohttp.WSMsgType.BINARY:
                    # Игнорируем бинарные сообщения
                    self.logger.debug("Received binary message, ignoring")
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    close_reason = "error"
                    if self._ws is not None:
                        exception = self._ws.exception()
                        close_code = getattr(exception, 'code', None)
                        self.logger.error(f"WebSocket error | code={close_code} | exception={exception}")
                    break
                elif msg.type == aiohttp.WSMsgType.CLOSED:
                    close_reason = "closed_by_server"
                    if self._ws is not None:
                        close_code = self._ws.close_code
                    break
                elif msg.type == aiohttp.WSMsgType.CLOSING:
                    close_reason = "closing"
                    if self._ws is not None:
                        close_code = self._ws.close_code
                    self.logger.debug(f"WebSocket closing | code={close_code}")
            
            # Если цикл завершился без break - значит сообщения закончились
            if close_reason == "unknown":
                close_reason = "no_more_messages"
                self.logger.warning("WebSocket async for loop ended without explicit CLOSED/ERROR message")

        except asyncio.CancelledError:
            close_reason = "cancelled"
            self.logger.debug("WebSocket receive loop cancelled")
        except Exception as e:
            close_reason = "exception"
            self.logger.error(f"WebSocket receive error: {e}")

        finally:
            self._connected = False
            
            # Логируем причину закрытия
            if self._ws is not None and close_code is None:
                close_code = self._ws.close_code
            
            self.logger.warning(
                f"WebSocket disconnected | reason={close_reason} | "
                f"close_code={close_code} | "
                f"was_closed={self._ws.closed if self._ws else 'N/A'}"
            )
            
            # НЕ создаем новую задачу переподключения здесь!
            # Переподключение обрабатывается основным циклом в _connect_internal()

    async def _heartbeat_loop(self):
        """Цикл отправки heartbeat"""
        try:
            while self._running and self.is_connected:
                await asyncio.sleep(self.heartbeat_interval)

                if self.is_connected:
                    await self._send_ping()

        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.logger.debug(f"Heartbeat error: {e}")

    async def _handle_message(self, data: str):
        """Обработка входящего сообщения"""
        try:
            # Пропускаем пустые сообщения
            if not data or not data.strip():
                self.logger.debug("Received empty message, ignoring")
                return

            message = json.loads(data)

            msg_type = message.get("type", "")

            if msg_type == "price_update":
                await self._handle_price_update(message)
            elif msg_type == "position_update":
                await self._handle_position_update(message)
            elif msg_type == "error":
                self.logger.warning(f"WebSocket error message: {message}")
            elif msg_type == "subscribed":
                self.logger.debug(f"Subscription confirmed: {message}")
            elif msg_type == "pong":
                self.logger.debug("Pong received")
            else:
                self.logger.debug(f"Unknown message type: {msg_type}")

        except json.JSONDecodeError as e:
            # Не логируем ошибку для пустых строк (это нормально)
            if data and data.strip():
                self.logger.debug(f"Non-JSON message received: {data[:100]}")
        except Exception as e:
            self.logger.error(f"Error handling WebSocket message: {e}")

    async def _handle_price_update(self, message: Dict[str, Any]):
        """Обработка обновления цены"""
        market = message.get("market", "").upper()
        if not market:
            return

        price_data = {
            "bid": float(message.get("bid", 0)),
            "ask": float(message.get("ask", 0)),
            "mark_price": float(message.get("mark_price", 0)),
            "timestamp": message.get("timestamp", datetime.now().isoformat())
        }

        # Обновляем кэш
        self._prices[market] = price_data

        # Вызываем callbacks
        if market in self._price_callbacks:
            for callback in self._price_callbacks[market]:
                try:
                    if asyncio.iscoroutinefunction(callback):
                        await callback(market, price_data)
                    else:
                        callback(market, price_data)
                except Exception as e:
                    self.logger.error(f"Price callback error: {e}")

    async def _handle_position_update(self, message: Dict[str, Any]):
        """Обработка обновления позиции"""
        for callback in self._position_callbacks:
            try:
                if asyncio.iscoroutinefunction(callback):
                    await callback(message)
                else:
                    callback(message)
            except Exception as e:
                self.logger.error(f"Position callback error: {e}")

    async def _send_subscribe(self, market: str):
        """Отправить подписку на рынок"""
        if not self.is_connected:
            return

        message = {
            "type": "subscribe",
            "channel": "prices",
            "market": market.upper()
        }

        try:
            if self._ws is not None:
                await self._ws.send_json(message)
                self.logger.debug(f"Sent subscribe: {market}")
        except Exception as e:
            self.logger.error(f"Failed to send subscribe: {e}")

    async def _send_unsubscribe(self, market: str):
        """Отправить отписку от рынка"""
        if not self.is_connected:
            return

        message = {
            "type": "unsubscribe",
            "channel": "prices",
            "market": market.upper()
        }

        try:
            if self._ws is not None:
                await self._ws.send_json(message)
                self.logger.debug(f"Sent unsubscribe: {market}")
        except Exception as e:
            self.logger.error(f"Failed to send unsubscribe: {e}")

    async def _send_ping(self):
        """Отправить ping"""
        if not self.is_connected:
            return

        try:
            if self._ws is not None:
                await self._ws.send_json({"type": "ping"})
        except Exception as e:
            self.logger.debug(f"Failed to send ping: {e}")

    async def disconnect(self):
        """Отключиться от WebSocket"""
        self._running = False

        # Отменяем таски
        if self._receive_task and not self._receive_task.done():
            self._receive_task.cancel()
            try:
                await self._receive_task
            except asyncio.CancelledError:
                pass

        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass

        # Закрываем соединение
        if self._ws and not self._ws.closed:
            await self._ws.close()

        # Закрываем сессию
        if self._session and not self._session.closed:
            await self._session.close()

        self._connected = False
        self.logger.info("WebSocket disconnected")

    async def wait_for_price(
        self,
        market: str,
        timeout: float = 10.0
    ) -> Optional[Dict[str, float]]:
        """
        Дождаться получения цены рынка.

        Args:
            market: Название рынка
            timeout: Таймаут в секундах

        Returns:
            Данные о цене или None
        """
        market = market.upper()
        start_time = asyncio.get_event_loop().time()

        # Если уже есть цена в кэше
        if market in self._prices:
            return self._prices[market]

        # Подписываемся если еще не подписаны
        if market not in self._subscribed_markets:
            self.subscribe_market(market)

        # Ждем цену
        while asyncio.get_event_loop().time() - start_time < timeout:
            if market in self._prices:
                return self._prices[market]
            await asyncio.sleep(0.1)

        return None


class PriceCache:
    """
    Простой кэш цен для использования без WebSocket.

    Получает цены через REST API с кэшированием.
    """

    def __init__(
        self,
        client,
        cache_ttl: float = 5.0,
        logger=None
    ):
        """
        Args:
            client: VariationalClient для API запросов
            cache_ttl: Время жизни кэша в секундах
            logger: Логгер
        """
        self.client = client
        self.cache_ttl = cache_ttl
        self.logger = logger or setup_logger()

        self._cache: Dict[str, Dict[str, Any]] = {}

    async def get_price(self, market: str) -> Optional[Dict[str, float]]:
        """
        Получить цену рынка (из кэша или API).

        Args:
            market: Название рынка

        Returns:
            Dict с bid, ask, mark_price
        """
        market = market.upper()
        now = datetime.now().timestamp()

        # Проверяем кэш
        if market in self._cache:
            cached = self._cache[market]
            if now - cached["timestamp"] < self.cache_ttl:
                return cached["price"]

        # Запрашиваем через API
        try:
            quote = await self.client.get_indicative_quote(market, 1)

            price_data = {
                "bid": float(quote.get("bid", 0)),
                "ask": float(quote.get("ask", 0)),
                "mark_price": float(quote.get("mark_price", 0))
            }

            # Сохраняем в кэш
            self._cache[market] = {
                "price": price_data,
                "timestamp": now
            }

            return price_data

        except Exception as e:
            self.logger.error(f"Failed to get price for {market}: {e}")
            return None

    async def get_mark_price(self, market: str) -> Optional[float]:
        """Получить mark price"""
        price_data = await self.get_price(market)
        return price_data.get("mark_price") if price_data else None

    def invalidate(self, market: Optional[str] = None):
        """Инвалидировать кэш"""
        if market:
            self._cache.pop(market.upper(), None)
        else:
            self._cache.clear()
