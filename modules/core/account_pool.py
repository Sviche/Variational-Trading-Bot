"""
Account Pool - Пул аккаунтов с управлением состоянием

Адаптировано из Extended-bot для Variational Protocol
"""

import asyncio
import random
from typing import Optional, Dict, Any, List, Set
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum

from modules.core.logger import setup_logger
from modules.core.variational_client import VariationalClient
from modules.data.database import DatabaseManager


class AccountState(Enum):
    """Состояния аккаунта в пуле"""
    AVAILABLE = "available"          # Свободен для торговли
    BUSY = "busy"                    # В процессе торговли
    COOLDOWN = "cooldown"            # На кулдауне после торговли
    POSITION_OPEN = "position_open"  # Есть открытая позиция
    ERROR = "error"                  # Ошибка (временно недоступен)
    DISABLED = "disabled"            # Отключен вручную


@dataclass
class PooledAccount:
    """Аккаунт в пуле с метаданными"""
    name: str
    eth_address: str
    eth_private_key: str
    proxy: Optional[str] = None

    # Состояние
    state: AccountState = AccountState.AVAILABLE
    state_changed_at: datetime = field(default_factory=datetime.now)

    # Кулдаун
    cooldown_until: Optional[datetime] = None

    # Статистика
    trades_count: int = 0
    last_trade_at: Optional[datetime] = None
    errors_count: int = 0
    last_error: Optional[str] = None

    # Текущая позиция
    current_position: Optional[Dict[str, Any]] = None

    # JWT валидность
    jwt_token: Optional[str] = None
    jwt_expires_at: Optional[datetime] = None
    
    # Cloudflare cookies и fingerprint
    cf_clearance: Optional[str] = None
    cf_user_agent: Optional[str] = None  # Критично для Cloudflare fingerprint!

    @property
    def is_available(self) -> bool:
        """Проверка доступности для торговли"""
        if self.state != AccountState.AVAILABLE:
            return False
        if self.cooldown_until and datetime.now() < self.cooldown_until:
            return False
        return True

    @property
    def has_valid_jwt(self) -> bool:
        """Проверка валидности JWT"""
        if not self.jwt_token:
            return False
        if self.jwt_expires_at and datetime.now() >= self.jwt_expires_at:
            return False
        return True


class AccountPool:
    """
    Пул аккаунтов с управлением состоянием.

    Features:
    - Выделение аккаунтов для батч-торговли
    - Отслеживание кулдаунов
    - Управление состояниями
    - Статистика по аккаунтам

    Usage:
        pool = AccountPool(db)
        await pool.initialize()

        # Получить группу аккаунтов для батча
        accounts = pool.acquire_batch(count=6)

        # После торговли
        pool.release_accounts(accounts, cooldown_seconds=300)
    """

    def __init__(
        self,
        db: DatabaseManager,
        logger=None,
        default_cooldown: int = 300,
        max_errors_before_disable: int = 5
    ):
        """
        Инициализация пула.

        Args:
            db: Менеджер базы данных
            logger: Логгер
            default_cooldown: Кулдаун по умолчанию (секунды)
            max_errors_before_disable: Макс. ошибок перед отключением
        """
        self.db = db
        self.logger = logger or setup_logger()
        self.default_cooldown = default_cooldown
        self.max_errors = max_errors_before_disable

        # Пул аккаунтов
        self._accounts: Dict[str, PooledAccount] = {}

        # Блокировка для потокобезопасности
        self._lock = asyncio.Lock()

        # Аккаунты в процессе торговли
        self._busy_accounts: Set[str] = set()

    @property
    def total_count(self) -> int:
        """Общее количество аккаунтов"""
        return len(self._accounts)

    @property
    def available_count(self) -> int:
        """Количество доступных аккаунтов"""
        return sum(1 for acc in self._accounts.values() if acc.is_available)

    @property
    def busy_count(self) -> int:
        """Количество занятых аккаунтов"""
        return len(self._busy_accounts)

    async def initialize(self):
        """Инициализация пула из БД"""
        self.logger.info("Initializing account pool...")

        # Загружаем зарегистрированные аккаунты из БД
        db_accounts = self.db.get_registered_accounts()
        if not db_accounts:
            # Фоллбэк: если registered-аккаунтов ещё нет, но ключи уже
            # синхронизированы из файлов, всё равно поднимаем их в пул.
            # JWT будет получен лениво перед первой сделкой.
            db_accounts = self.db.get_all_accounts()
            if db_accounts:
                self.logger.warning(
                    "No registered accounts in DB, falling back to all synced accounts "
                    "and re-authenticating on demand"
                )

        async with self._lock:
            for acc in db_accounts:
                jwt_expires = None
                if acc.get('jwt_expires_at'):
                    try:
                        jwt_expires = datetime.fromisoformat(acc['jwt_expires_at'])
                    except:
                        pass

                pooled = PooledAccount(
                    name=acc['name'],
                    eth_address=acc['eth_address'],
                    eth_private_key=acc['eth_private_key'],
                    proxy=acc.get('proxy'),
                    jwt_token=acc.get('jwt_token'),
                    jwt_expires_at=jwt_expires,
                    # Cloudflare cookies и fingerprint
                    cf_clearance=acc.get('cf_clearance'),
                    # User-Agent из Capsolver - критично для Cloudflare!
                    cf_user_agent=acc.get('cf_user_agent')
                )

                self._accounts[acc['name']] = pooled

        self.logger.info(
            f"Account pool initialized | total={self.total_count} | "
            f"available={self.available_count}"
        )

    async def reload(self):
        """Перезагрузить пул из БД"""
        async with self._lock:
            self._accounts.clear()
            self._busy_accounts.clear()

        await self.initialize()

    def get_account(self, name: str) -> Optional[PooledAccount]:
        """Получить аккаунт по имени"""
        return self._accounts.get(name)

    def get_account_by_address(self, eth_address: str) -> Optional[PooledAccount]:
        """Получить аккаунт по ETH адресу"""
        eth_address = eth_address.lower()
        for acc in self._accounts.values():
            if acc.eth_address.lower() == eth_address:
                return acc
        return None

    def acquire_batch(
        self,
        count: int,
        require_valid_jwt: bool = True,
        exclude_with_positions: bool = True
    ) -> List[PooledAccount]:
        """
        Выделить группу аккаунтов для батча.

        Args:
            count: Необходимое количество аккаунтов
            require_valid_jwt: Требовать валидный JWT
            exclude_with_positions: Исключать аккаунты с позициями

        Returns:
            Список выделенных аккаунтов
        """
        available = []

        for acc in self._accounts.values():
            if not acc.is_available:
                continue

            if acc.name in self._busy_accounts:
                continue

            if require_valid_jwt and not acc.has_valid_jwt:
                continue

            if exclude_with_positions and acc.current_position:
                continue

            available.append(acc)

        if len(available) < count:
            self.logger.debug(
                f"Not enough available accounts | "
                f"requested={count} | available={len(available)}"
            )
            count = len(available)

        # Выбираем случайные аккаунты
        selected = random.sample(available, min(count, len(available)))

        # Помечаем как занятые
        for acc in selected:
            acc.state = AccountState.BUSY
            acc.state_changed_at = datetime.now()
            self._busy_accounts.add(acc.name)

        self.logger.debug(
            f"Acquired {len(selected)} accounts for batch"
        )

        return selected

    def release_account(
        self,
        name: str,
        cooldown_seconds: Optional[int] = None,
        error: Optional[str] = None,
        increment_trades: bool = True
    ):
        """
        Освободить аккаунт после торговли.

        Args:
            name: Имя аккаунта
            cooldown_seconds: Время кулдауна (None = default)
            error: Сообщение об ошибке (если была)
            increment_trades: Увеличить счетчик сделок
        """
        if name not in self._accounts:
            return

        acc = self._accounts[name]

        # Убираем из занятых
        self._busy_accounts.discard(name)

        # Обновляем статистику
        if increment_trades:
            acc.trades_count += 1
            acc.last_trade_at = datetime.now()

        # Обработка ошибки
        if error:
            acc.errors_count += 1
            acc.last_error = error

            if acc.errors_count >= self.max_errors:
                acc.state = AccountState.DISABLED
                acc.state_changed_at = datetime.now()
                self.logger.warning(
                    f"Account disabled due to errors | name={name} | "
                    f"errors={acc.errors_count}"
                )
                return
            else:
                acc.state = AccountState.ERROR
                acc.state_changed_at = datetime.now()
        else:
            # Сбрасываем счетчик ошибок при успехе
            acc.errors_count = 0

        # Устанавливаем кулдаун
        cooldown = cooldown_seconds or self.default_cooldown
        acc.cooldown_until = datetime.now() + timedelta(seconds=cooldown)
        acc.state = AccountState.COOLDOWN
        acc.state_changed_at = datetime.now()

        self.logger.debug(
            f"Account released | name={name} | cooldown={cooldown}s"
        )

    def release_accounts(
        self,
        accounts: List[PooledAccount],
        cooldown_seconds: Optional[int] = None
    ):
        """Освободить несколько аккаунтов"""
        for acc in accounts:
            self.release_account(acc.name, cooldown_seconds)

    def set_position(
        self,
        name: str,
        position: Optional[Dict[str, Any]]
    ):
        """
        Установить информацию о позиции аккаунта.

        Args:
            name: Имя аккаунта
            position: Данные позиции (None если нет)
        """
        if name not in self._accounts:
            return

        acc = self._accounts[name]
        acc.current_position = position

        if position:
            acc.state = AccountState.POSITION_OPEN
        elif acc.state == AccountState.POSITION_OPEN:
            # Позиция закрыта - переходим в кулдаун
            acc.cooldown_until = datetime.now() + timedelta(
                seconds=self.default_cooldown
            )
            acc.state = AccountState.COOLDOWN

        acc.state_changed_at = datetime.now()

    def enable_account(self, name: str):
        """Включить отключенный аккаунт"""
        if name not in self._accounts:
            return

        acc = self._accounts[name]
        acc.state = AccountState.AVAILABLE
        acc.state_changed_at = datetime.now()
        acc.errors_count = 0
        acc.last_error = None

        self.logger.info(f"Account enabled: {name}")

    def disable_account(self, name: str, reason: str = "Manual"):
        """Отключить аккаунт"""
        if name not in self._accounts:
            return

        acc = self._accounts[name]
        acc.state = AccountState.DISABLED
        acc.state_changed_at = datetime.now()
        acc.last_error = reason

        self._busy_accounts.discard(name)

        self.logger.info(f"Account disabled: {name} | reason={reason}")

    def update_cooldowns(self):
        """Обновить статусы кулдаунов (вызывать периодически)"""
        now = datetime.now()

        for acc in self._accounts.values():
            if acc.state == AccountState.COOLDOWN:
                if acc.cooldown_until and now >= acc.cooldown_until:
                    acc.state = AccountState.AVAILABLE
                    acc.state_changed_at = now
                    acc.cooldown_until = None

            # Также проверяем ERROR - автоматически восстанавливаем через время
            elif acc.state == AccountState.ERROR:
                if (now - acc.state_changed_at).total_seconds() > 60:
                    acc.state = AccountState.AVAILABLE
                    acc.state_changed_at = now

    def get_statistics(self) -> Dict[str, Any]:
        """Получить статистику пула"""
        stats = {
            'total': self.total_count,
            'available': 0,
            'busy': self.busy_count,
            'cooldown': 0,
            'position_open': 0,
            'error': 0,
            'disabled': 0,
            'total_trades': 0,
            'total_errors': 0
        }

        for acc in self._accounts.values():
            if acc.is_available:
                stats['available'] += 1
            elif acc.state == AccountState.COOLDOWN:
                stats['cooldown'] += 1
            elif acc.state == AccountState.POSITION_OPEN:
                stats['position_open'] += 1
            elif acc.state == AccountState.ERROR:
                stats['error'] += 1
            elif acc.state == AccountState.DISABLED:
                stats['disabled'] += 1

            stats['total_trades'] += acc.trades_count
            stats['total_errors'] += acc.errors_count

        return stats

    def get_accounts_with_positions(self) -> List[PooledAccount]:
        """Получить аккаунты с открытыми позициями"""
        return [
            acc for acc in self._accounts.values()
            if acc.current_position is not None
        ]

    async def create_client(
        self,
        account: PooledAccount
    ) -> VariationalClient:
        """
        Создать клиент для аккаунта.

        Args:
            account: Аккаунт из пула

        Returns:
            Инстанс VariationalClient
        """
        return VariationalClient(
            eth_private_key=account.eth_private_key,
            proxy=account.proxy,
            logger=self.logger,
            jwt_token=account.jwt_token,
            jwt_expires_at=account.jwt_expires_at,
            cf_clearance=account.cf_clearance,
            # Передаем User-Agent из Capsolver - критично для Cloudflare fingerprint!
            cf_user_agent=account.cf_user_agent
        )
