"""
Price Manager - Получение цен через REST API

Использует публичный REST API Variational для получения рыночных данных.
Заменяет WebSocket для простоты и надежности.

API Endpoint: https://omni-client-api.prod.ap-northeast-1.variational.io/metadata/stats
Rate Limits: 10 requests per 10 seconds per IP
"""

import asyncio
import aiohttp
from typing import Optional, Dict, Any, List
from datetime import datetime
from dataclasses import dataclass

from modules.core.logger import setup_logger
from modules.core.constants import PRICE_API_URL, PRICE_CACHE_TTL


@dataclass
class PriceData:
    """Данные о цене рынка"""
    ticker: str
    mark_price: float
    bid: float
    ask: float
    funding_rate: float
    volume_24h: float
    updated_at: datetime
    
    @property
    def spread(self) -> float:
        """Спред между bid и ask"""
        if self.bid > 0:
            return (self.ask - self.bid) / self.bid * 100
        return 0.0


class PriceManager:
    """
    Менеджер цен через REST API.
    
    Получает цены всех рынков одним запросом и кэширует их.
    Гораздо проще и надежнее WebSocket.
    
    Usage:
        price_manager = PriceManager()
        await price_manager.start()
        
        price = price_manager.get_price("WLD")
        mark_price = price_manager.get_mark_price("BTC")
        
        await price_manager.stop()
    """
    
    def __init__(
        self,
        api_url: str = PRICE_API_URL,
        cache_ttl: float = PRICE_CACHE_TTL,
        update_interval: float = 5.0,
        logger=None
    ):
        """
        Args:
            api_url: URL REST API для получения статистики
            cache_ttl: Время жизни кэша (сек)
            update_interval: Интервал автообновления (сек)
            logger: Логгер
        """
        self.api_url = api_url
        self.cache_ttl = cache_ttl
        self.update_interval = update_interval
        self.logger = logger or setup_logger()
        
        # Кэш цен по тикерам
        self._prices: Dict[str, PriceData] = {}
        self._last_update: Optional[datetime] = None
        self._raw_data: Dict[str, Any] = {}
        
        # Состояние
        self._running = False
        self._session: Optional[aiohttp.ClientSession] = None
        self._update_task: Optional[asyncio.Task] = None
        
        # Статистика
        self._request_count = 0
        self._error_count = 0
    
    @property
    def is_running(self) -> bool:
        """Проверка работы менеджера"""
        return self._running
    
    @property
    def cache_age(self) -> float:
        """Возраст кэша в секундах"""
        if self._last_update is None:
            return float('inf')
        return (datetime.now() - self._last_update).total_seconds()
    
    @property
    def is_cache_valid(self) -> bool:
        """Валиден ли кэш"""
        return self.cache_age < self.cache_ttl
    
    def get_price(self, ticker: str) -> Optional[PriceData]:
        """
        Получить данные о цене рынка.
        
        Args:
            ticker: Тикер (например, "WLD", "BTC")
            
        Returns:
            PriceData или None если нет данных
        """
        return self._prices.get(ticker.upper())
    
    def get_mark_price(self, ticker: str) -> Optional[float]:
        """
        Получить mark price рынка.
        
        Args:
            ticker: Тикер
            
        Returns:
            Mark price или None
        """
        price_data = self.get_price(ticker)
        return price_data.mark_price if price_data else None
    
    def get_bid(self, ticker: str) -> Optional[float]:
        """Получить лучший bid"""
        price_data = self.get_price(ticker)
        return price_data.bid if price_data else None
    
    def get_ask(self, ticker: str) -> Optional[float]:
        """Получить лучший ask"""
        price_data = self.get_price(ticker)
        return price_data.ask if price_data else None
    
    def get_all_tickers(self) -> List[str]:
        """Получить список всех доступных тикеров"""
        return list(self._prices.keys())
    
    def get_platform_stats(self) -> Dict[str, Any]:
        """Получить общую статистику платформы"""
        return {
            'total_volume_24h': self._raw_data.get('total_volume_24h'),
            'tvl': self._raw_data.get('tvl'),
            'open_interest': self._raw_data.get('open_interest'),
            'num_markets': self._raw_data.get('num_markets'),
        }
    
    async def start(self):
        """Запустить менеджер с автообновлением"""
        if self._running:
            return
            
        self._running = True
        self.logger.info(f"Starting PriceManager | url={self.api_url}")
        
        # Создаем сессию
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        
        # Первоначальная загрузка
        await self.refresh()
        
        # Запускаем автообновление
        self._update_task = asyncio.create_task(self._update_loop())
        
        self.logger.success(f"PriceManager started | tickers={len(self._prices)}")
    
    async def stop(self):
        """Остановить менеджер"""
        self._running = False
        
        if self._update_task:
            self._update_task.cancel()
            try:
                await self._update_task
            except asyncio.CancelledError:
                pass
            self._update_task = None
        
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None
        
        self.logger.info("PriceManager stopped")
    
    async def refresh(self) -> bool:
        """
        Обновить кэш цен из API.
        
        Returns:
            True если успешно
        """
        try:
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession()
            
            async with self._session.get(
                f"{self.api_url}/metadata/stats",
                timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                self._request_count += 1
                
                if resp.status != 200:
                    self._error_count += 1
                    self.logger.warning(f"Price API error | status={resp.status}")
                    return False
                
                data = await resp.json()
                self._raw_data = data
                
                # Парсим listings
                listings = data.get('listings', [])
                
                for listing in listings:
                    ticker = listing.get('ticker', '').upper()
                    if not ticker:
                        continue
                    
                    # Парсим quotes (берем size_1k для минимального размера)
                    quotes = listing.get('quotes', {})
                    size_1k = quotes.get('size_1k', {})
                    
                    # Если нет quotes для size_1k, пробуем size_100k
                    if not size_1k:
                        size_1k = quotes.get('size_100k', {})
                    
                    try:
                        price_data = PriceData(
                            ticker=ticker,
                            mark_price=float(listing.get('mark_price', 0)),
                            bid=float(size_1k.get('bid', 0)),
                            ask=float(size_1k.get('ask', 0)),
                            funding_rate=float(listing.get('funding_rate', 0)),
                            volume_24h=float(listing.get('volume_24h', 0)),
                            updated_at=datetime.now()
                        )
                        self._prices[ticker] = price_data
                    except (ValueError, TypeError) as e:
                        self.logger.debug(f"Failed to parse price for {ticker}: {e}")
                
                self._last_update = datetime.now()
                self.logger.debug(
                    f"Prices updated | tickers={len(self._prices)} | "
                    f"age={self.cache_age:.1f}s"
                )
                return True
                
        except asyncio.TimeoutError:
            self._error_count += 1
            self.logger.debug("Price API timeout")
            return False
        except aiohttp.ClientError as e:
            self._error_count += 1
            self.logger.warning(f"Price API client error: {e}")
            return False
        except Exception as e:
            self._error_count += 1
            self.logger.error(f"Price API error: {e}")
            return False
    
    async def _update_loop(self):
        """Цикл автообновления цен"""
        while self._running:
            try:
                await asyncio.sleep(self.update_interval)
                
                if self._running:
                    await self.refresh()
                    
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.logger.error(f"Price update error: {e}")
                await asyncio.sleep(self.update_interval)
    
    async def wait_for_price(
        self,
        ticker: str,
        timeout: float = 10.0
    ) -> Optional[PriceData]:
        """
        Дождаться появления цены для тикера.
        
        Args:
            ticker: Тикер
            timeout: Таймаут ожидания
            
        Returns:
            PriceData или None по таймауту
        """
        ticker = ticker.upper()
        start = datetime.now()
        
        while (datetime.now() - start).total_seconds() < timeout:
            price = self.get_price(ticker)
            if price:
                return price
            
            # Пробуем обновить
            await self.refresh()
            
            if self.get_price(ticker):
                return self.get_price(ticker)
            
            await asyncio.sleep(0.5)
        
        return None
    
    def get_statistics(self) -> Dict[str, Any]:
        """Получить статистику менеджера"""
        return {
            'running': self._running,
            'tickers_count': len(self._prices),
            'cache_age_seconds': self.cache_age,
            'cache_valid': self.is_cache_valid,
            'total_requests': self._request_count,
            'total_errors': self._error_count,
            'last_update': self._last_update.isoformat() if self._last_update else None,
        }


# Для обратной совместимости с WebSocketManager
class PriceManagerCompat:
    """
    Обертка для совместимости с интерфейсом WebSocketManager.
    
    Позволяет использовать PriceManager как drop-in замену.
    """
    
    def __init__(self, price_manager: PriceManager):
        self._pm = price_manager
    
    @property
    def is_connected(self) -> bool:
        return self._pm.is_running and self._pm.is_cache_valid
    
    def get_price(self, market: str) -> Optional[Dict[str, float]]:
        """Получить цену в формате WebSocketManager"""
        price_data = self._pm.get_price(market)
        if price_data:
            return {
                'bid': price_data.bid,
                'ask': price_data.ask,
                'mark_price': price_data.mark_price
            }
        return None
    
    def get_mark_price(self, market: str) -> Optional[float]:
        return self._pm.get_mark_price(market)
    
    def subscribe_market(self, market: str, callback=None):
        """Для совместимости - ничего не делаем, т.к. REST API"""
        pass
    
    async def connect(self):
        """Запустить PriceManager"""
        await self._pm.start()
    
    async def disconnect(self):
        """Остановить PriceManager"""
        await self._pm.stop()
