"""
Market Limits Manager - Управление лимитами рынков

Модуль для загрузки и использования min_qty и min_qty_tick из базы данных.
"""

import json
from pathlib import Path
from typing import Optional, Dict, Any
from decimal import Decimal

from modules.core.logger import setup_logger


class MarketLimitsManager:
    """
    Менеджер лимитов рынков.
    
    Загружает данные из market_limits.json и предоставляет
    удобный интерфейс для получения min_qty и min_qty_tick.
    
    Usage:
        limits = MarketLimitsManager()
        
        min_qty = limits.get_min_qty("BTC", side="bid")
        min_tick = limits.get_min_qty_tick("ETH")
        
        # Округление количества до допустимого тика
        rounded = limits.round_qty("WLD", 123.456789, side="ask")
    """
    
    def __init__(self, limits_file: Optional[Path] = None):
        """
        Args:
            limits_file: Путь к JSON файлу с лимитами
                        (по умолчанию database/market_limits.json)
        """
        self.logger = setup_logger()
        
        if limits_file is None:
            limits_file = Path(__file__).parent.parent.parent / "database" / "market_limits.json"
        
        self.limits_file = limits_file
        self._limits: Dict[str, Any] = {}
        
        self._load_limits()
    
    def _load_limits(self):
        """Загрузить лимиты из JSON файла"""
        if not self.limits_file.exists():
            self.logger.warning(f"Файл с лимитами не найден: {self.limits_file}")
            self.logger.warning("Запустите tests/collect_market_limits.py для сбора данных")
            return
        
        try:
            with open(self.limits_file, 'r', encoding='utf-8') as f:
                self._limits = json.load(f)
            
            self.logger.info(f"Загружено лимитов для {len(self._limits)} рынков")
        except Exception as e:
            self.logger.error(f"Ошибка загрузки лимитов: {e}")
    
    def get_limits(self, underlying: str, side: str = "bid") -> Optional[Dict[str, Any]]:
        """
        Получить лимиты для рынка.
        
        Args:
            underlying: Название монеты (BTC, ETH, WLD)
            side: "bid" или "ask"
            
        Returns:
            Dict с min_qty, min_qty_tick, max_qty или None
        """
        ticker = underlying.upper()
        
        if ticker not in self._limits:
            return None
        
        limits_key = f"{side}_limits"
        return self._limits[ticker].get(limits_key)
    
    def get_min_qty(self, underlying: str, side: str = "bid") -> Optional[str]:
        """
        Получить минимальное количество для рынка.
        
        Args:
            underlying: Название монеты
            side: "bid" или "ask"
            
        Returns:
            Минимальное количество как строка или None
        """
        limits = self.get_limits(underlying, side)
        return limits.get('min_qty') if limits else None
    
    def get_min_qty_tick(self, underlying: str, side: str = "bid") -> Optional[str]:
        """
        Получить минимальный тик (шаг) для рынка.
        
        Args:
            underlying: Название монеты
            side: "bid" или "ask"
            
        Returns:
            Минимальный тик как строка или None
        """
        limits = self.get_limits(underlying, side)
        return limits.get('min_qty_tick') if limits else None
    
    def get_max_qty(self, underlying: str, side: str = "bid") -> Optional[str]:
        """
        Получить максимальное количество для рынка.
        
        Args:
            underlying: Название монеты
            side: "bid" или "ask"
            
        Returns:
            Максимальное количество как строка или None
        """
        limits = self.get_limits(underlying, side)
        return limits.get('max_qty') if limits else None
    
    def round_qty(
        self,
        underlying: str,
        qty: float,
        side: str = "bid",
        round_up: bool = False
    ) -> str:
        """
        Округлить количество до допустимого тика.
        
        Args:
            underlying: Название монеты
            qty: Количество для округления
            side: "bid" или "ask"
            round_up: True для округления вверх, False для вниз
            
        Returns:
            Округленное количество как строка
            
        Example:
            >>> limits.round_qty("BTC", 0.0012345, "bid")
            "0.001234"  # если min_qty_tick = 0.000001
        """
        min_tick = self.get_min_qty_tick(underlying, side)
        
        if not min_tick:
            # Если нет данных, возвращаем исходное с 6 знаками
            return f"{qty:.6f}".rstrip('0').rstrip('.')
        
        try:
            tick_decimal = Decimal(min_tick)
            qty_decimal = Decimal(str(qty))
            
            # Количество знаков после запятой в тике
            tick_str = str(min_tick)
            if '.' in tick_str:
                decimals = len(tick_str.split('.')[1].rstrip('0'))
            else:
                decimals = 0
            
            # Округляем
            if round_up:
                # Округление вверх до ближайшего тика
                remainder = qty_decimal % tick_decimal
                if remainder != 0:
                    rounded = qty_decimal + (tick_decimal - remainder)
                else:
                    rounded = qty_decimal
            else:
                # Округление вниз до ближайшего тика
                rounded = (qty_decimal // tick_decimal) * tick_decimal
            
            # Форматируем с нужным количеством знаков
            result = f"{rounded:.{decimals}f}".rstrip('0').rstrip('.')
            
            return result
            
        except Exception as e:
            self.logger.error(f"Ошибка округления qty для {underlying}: {e}")
            return f"{qty:.6f}".rstrip('0').rstrip('.')
    
    def validate_qty(
        self,
        underlying: str,
        qty: float,
        side: str = "bid"
    ) -> tuple[bool, Optional[str]]:
        """
        Проверить корректность количества.
        
        Args:
            underlying: Название монеты
            qty: Количество для проверки
            side: "bid" или "ask"
            
        Returns:
            (valid: bool, error_message: Optional[str])
            
        Example:
            >>> valid, error = limits.validate_qty("BTC", 0.0001, "bid")
            >>> if not valid:
            ...     print(error)
        """
        limits = self.get_limits(underlying, side)
        
        if not limits:
            return True, None  # Нет данных - считаем валидным
        
        try:
            min_qty = float(limits.get('min_qty', 0))
            max_qty = float(limits.get('max_qty', float('inf')))
            
            if qty < min_qty:
                return False, f"Qty {qty} меньше минимального {min_qty}"
            
            if qty > max_qty:
                return False, f"Qty {qty} больше максимального {max_qty}"
            
            # Проверка кратности тику
            min_tick = limits.get('min_qty_tick')
            if min_tick:
                tick_decimal = Decimal(min_tick)
                qty_decimal = Decimal(str(qty))
                remainder = qty_decimal % tick_decimal
                
                if remainder != 0:
                    return False, f"Qty {qty} не кратно тику {min_tick}"
            
            return True, None
            
        except Exception as e:
            self.logger.error(f"Ошибка валидации qty для {underlying}: {e}")
            return True, None
    
    def get_all_markets(self) -> list[str]:
        """Получить список всех рынков в базе"""
        return list(self._limits.keys())
    
    def has_market(self, underlying: str) -> bool:
        """Проверить наличие рынка в базе"""
        return underlying.upper() in self._limits
    
    def get_price_info(self, underlying: str) -> Optional[Dict[str, float]]:
        """
        Получить информацию о ценах рынка на момент сбора лимитов.
        
        Args:
            underlying: Название монеты
            
        Returns:
            Dict с mark_price, bid, ask или None
        """
        ticker = underlying.upper()
        
        if ticker not in self._limits:
            return None
        
        return self._limits[ticker].get('prices')


# Глобальный экземпляр для удобства
_global_limits_manager = None


def get_limits_manager() -> MarketLimitsManager:
    """Получить глобальный экземпляр MarketLimitsManager"""
    global _global_limits_manager
    
    if _global_limits_manager is None:
        _global_limits_manager = MarketLimitsManager()
    
    return _global_limits_manager
