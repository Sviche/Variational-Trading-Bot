"""
Database Manager - Работа с SQLite базой данных для Variational Bot
"""

import sqlite3
import re
from typing import List, Optional, Dict, Any
from pathlib import Path
from datetime import datetime, timedelta

from modules.core.logger import setup_logger


INLINE_COMMENT_RE = re.compile(r"\s+#.*$")


def strip_inline_comment(value: str) -> str:
    """Удалить хвостовой inline-комментарий вида ` ... # comment`."""
    if not value:
        return ""
    return INLINE_COMMENT_RE.sub("", value).strip()


def normalize_proxy(proxy: str) -> str:
    """
    Нормализовать прокси в формат http://user:pass@host:port
    
    Поддерживаемые форматы входа:
    - host:port:user:pass
    - host:port:user:pass:extra_params  
    - user:pass@host:port
    - http://user:pass@host:port
    """
    if not proxy:
        return ""
    
    proxy = strip_inline_comment(proxy)
    if not proxy:
        return ""
    
    # Уже в правильном формате
    if proxy.startswith('http://') or proxy.startswith('https://') or proxy.startswith('socks'):
        return proxy
    
    # Формат user:pass@host:port
    if '@' in proxy:
        return f"http://{proxy}"
    
    # Формат host:port:user:pass или host:port:user:pass:extra
    parts = proxy.split(':')
    
    if len(parts) >= 4:
        host = parts[0]
        port = parts[1]
        user = parts[2]
        password = parts[3]
        return f"http://{user}:{password}@{host}:{port}"
    elif len(parts) == 2:
        return f"http://{parts[0]}:{parts[1]}"
    
    return f"http://{proxy}"


class DatabaseManager:
    """
    Менеджер базы данных для хранения:
    - Credentials аккаунтов (ETH keys, JWT tokens, Cloudflare cookies)
    - Статистика торговли
    - История ордеров
    """

    def __init__(
        self,
        db_path: str = "database/variational_bot.db",
        logger=None,
        timeout: float = 30.0
    ):
        """
        Инициализация менеджера БД

        Args:
            db_path: Путь к файлу базы данных
            logger: Логгер
            timeout: Timeout для операций с БД (секунды)
        """
        self.db_path = db_path
        self.logger = logger or setup_logger()
        self.timeout = timeout

        # Создаем директорию если не существует
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        # Инициализируем БД
        self._init_database()

    def _init_database(self):
        """Инициализация структуры БД"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            cursor = conn.cursor()

            # Таблица аккаунтов (адаптирована для Variational)
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    account_number INTEGER,
                    eth_address TEXT,
                    eth_private_key TEXT,
                    proxy TEXT,
                    
                    -- JWT авторизация
                    jwt_token TEXT,
                    jwt_expires_at TIMESTAMP,
                    session_id TEXT,
                    
                    -- Cloudflare cookies (per-account для изоляции)
                    cf_clearance TEXT,
                    cf_clearance_expires_at TIMESTAMP,
                    cfbm_cookie TEXT,
                    cfbm_expires_at TIMESTAMP,
                    cfuvid_cookie TEXT,
                    
                    -- Статус регистрации
                    is_registered INTEGER DEFAULT 0,
                    referral_applied INTEGER DEFAULT 0,
                    referral_code TEXT,
                    registered_at TIMESTAMP,
                    
                    -- Депозит
                    deposited_amount REAL DEFAULT 0,
                    last_deposit_at TIMESTAMP,
                    
                    -- Метаданные
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            # Таблица приватных ключей для отслеживания незарегистрированных
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS private_keys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    eth_private_key TEXT UNIQUE NOT NULL,
                    eth_address TEXT,
                    proxy TEXT,
                    is_onboarded INTEGER DEFAULT 0,
                    account_name TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (account_name) REFERENCES accounts(name)
                )
            ''')

            # Запускаем миграции
            self._run_migrations(cursor)

            # Таблица ордеров
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_name TEXT NOT NULL,
                    rfq_id TEXT,
                    quote_id TEXT,
                    market TEXT NOT NULL,
                    side TEXT NOT NULL,
                    order_type TEXT NOT NULL,
                    amount REAL NOT NULL,
                    price REAL,
                    status TEXT,
                    is_reduce_only INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (account_name) REFERENCES accounts(name)
                )
            ''')

            # Таблица позиций
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS positions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_name TEXT NOT NULL,
                    market TEXT NOT NULL,
                    side TEXT NOT NULL,
                    size REAL NOT NULL,
                    entry_price REAL,
                    exit_price REAL,
                    pnl REAL,
                    opened_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    closed_at TIMESTAMP,
                    close_reason TEXT,
                    FOREIGN KEY (account_name) REFERENCES accounts(name)
                )
            ''')

            # Таблица статистики
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS statistics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date DATE NOT NULL,
                    total_orders INTEGER DEFAULT 0,
                    successful_orders INTEGER DEFAULT 0,
                    failed_orders INTEGER DEFAULT 0,
                    total_volume REAL DEFAULT 0,
                    total_pnl REAL DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            # Индексы для быстрого поиска
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_orders_account '
                'ON orders(account_name)'
            )
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_positions_account '
                'ON positions(account_name)'
            )
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_accounts_eth_address '
                'ON accounts(eth_address)'
            )

            conn.commit()
            conn.close()

            self.logger.info(f"База данных инициализирована: {self.db_path}")

        except Exception as e:
            self.logger.error(f"Ошибка инициализации БД: {e}")
            raise

    def _run_migrations(self, cursor):
        """
        Выполняет миграции для обновления схемы существующей БД.
        """
        # Получаем список существующих колонок в таблице accounts
        cursor.execute("PRAGMA table_info(accounts)")
        existing_columns = {row[1] for row in cursor.fetchall()}

        # Список новых колонок для миграции
        migrations = [
            ('jwt_token', 'TEXT'),
            ('jwt_expires_at', 'TIMESTAMP'),
            ('session_id', 'TEXT'),
            ('cf_clearance', 'TEXT'),
            ('cf_clearance_expires_at', 'TIMESTAMP'),
            ('cfbm_cookie', 'TEXT'),
            ('cfbm_expires_at', 'TIMESTAMP'),
            ('cfuvid_cookie', 'TEXT'),
            # User-Agent из Capsolver - критично для Cloudflare fingerprint!
            ('cf_user_agent', 'TEXT'),
            ('is_registered', 'INTEGER DEFAULT 0'),
            ('referral_applied', 'INTEGER DEFAULT 0'),
            ('referral_code', 'TEXT'),
            ('registered_at', 'TIMESTAMP'),
            ('deposited_amount', 'REAL DEFAULT 0'),
            ('last_deposit_at', 'TIMESTAMP'),
        ]

        for column_name, column_type in migrations:
            if column_name not in existing_columns:
                try:
                    cursor.execute(
                        f'ALTER TABLE accounts ADD COLUMN {column_name} {column_type}'
                    )
                    self.logger.debug(f"Миграция: добавлена колонка {column_name}")
                except Exception as e:
                    self.logger.debug(f"Колонка {column_name} уже существует: {e}")

    # =========================================================================
    # Методы для работы с аккаунтами
    # =========================================================================

    def save_account(
        self,
        name: str,
        account_number: Optional[int] = None,
        eth_address: Optional[str] = None,
        eth_private_key: Optional[str] = None,
        proxy: Optional[str] = None,
        jwt_token: Optional[str] = None,
        jwt_expires_at: Optional[str] = None,
        session_id: Optional[str] = None,
        cf_clearance: Optional[str] = None,
        cf_clearance_expires_at: Optional[str] = None,
        cfbm_cookie: Optional[str] = None,
        cfbm_expires_at: Optional[str] = None,
        cfuvid_cookie: Optional[str] = None,
        cf_user_agent: Optional[str] = None,
        is_registered: Optional[int] = None,
        referral_applied: Optional[int] = None,
        referral_code: Optional[str] = None,
        registered_at: Optional[str] = None,
        deposited_amount: Optional[float] = None,
        last_deposit_at: Optional[str] = None
    ) -> int:
        """
        Сохранить или обновить аккаунт

        Returns:
            ID записи в БД
        """
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            cursor = conn.cursor()

            # Проверяем существование
            cursor.execute('SELECT id FROM accounts WHERE name = ?', (name,))
            existing = cursor.fetchone()

            if existing:
                # Обновляем существующий
                cursor.execute('''
                    UPDATE accounts SET
                        account_number = COALESCE(?, account_number),
                        eth_address = COALESCE(?, eth_address),
                        eth_private_key = COALESCE(?, eth_private_key),
                        proxy = COALESCE(?, proxy),
                        jwt_token = COALESCE(?, jwt_token),
                        jwt_expires_at = COALESCE(?, jwt_expires_at),
                        session_id = COALESCE(?, session_id),
                        cf_clearance = COALESCE(?, cf_clearance),
                        cf_clearance_expires_at = COALESCE(?, cf_clearance_expires_at),
                        cfbm_cookie = COALESCE(?, cfbm_cookie),
                        cfbm_expires_at = COALESCE(?, cfbm_expires_at),
                        cfuvid_cookie = COALESCE(?, cfuvid_cookie),
                        cf_user_agent = COALESCE(?, cf_user_agent),
                        is_registered = COALESCE(?, is_registered),
                        referral_applied = COALESCE(?, referral_applied),
                        referral_code = COALESCE(?, referral_code),
                        registered_at = COALESCE(?, registered_at),
                        deposited_amount = COALESCE(?, deposited_amount),
                        last_deposit_at = COALESCE(?, last_deposit_at),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE name = ?
                ''', (
                    account_number, eth_address, eth_private_key, proxy,
                    jwt_token, jwt_expires_at, session_id,
                    cf_clearance, cf_clearance_expires_at,
                    cfbm_cookie, cfbm_expires_at, cfuvid_cookie, cf_user_agent,
                    is_registered, referral_applied, referral_code, registered_at,
                    deposited_amount, last_deposit_at,
                    name
                ))
                record_id = existing[0]
                self.logger.debug(f"Аккаунт {name} обновлен")
            else:
                # Создаем новый
                cursor.execute('''
                    INSERT INTO accounts (
                        name, account_number, eth_address, eth_private_key, proxy,
                        jwt_token, jwt_expires_at, session_id,
                        cf_clearance, cf_clearance_expires_at,
                        cfbm_cookie, cfbm_expires_at, cfuvid_cookie, cf_user_agent,
                        is_registered, referral_applied, referral_code, registered_at,
                        deposited_amount, last_deposit_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    name, account_number, eth_address, eth_private_key, proxy,
                    jwt_token, jwt_expires_at, session_id,
                    cf_clearance, cf_clearance_expires_at,
                    cfbm_cookie, cfbm_expires_at, cfuvid_cookie, cf_user_agent,
                    is_registered or 0, referral_applied or 0, referral_code, registered_at,
                    deposited_amount or 0, last_deposit_at
                ))
                record_id = cursor.lastrowid
                self.logger.debug(f"Аккаунт {name} создан")

            conn.commit()
            conn.close()

            return record_id if record_id is not None else 0

        except Exception as e:
            self.logger.error(f"Ошибка сохранения аккаунта {name}: {e}")
            raise

    def get_next_account_number(self) -> int:
        """Получить следующий свободный номер аккаунта"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            cursor = conn.cursor()
            
            # Получаем максимальный номер
            cursor.execute('SELECT MAX(account_number) FROM accounts')
            max_num = cursor.fetchone()[0]
            
            conn.close()
            
            return (max_num or 0) + 1
            
        except Exception as e:
            self.logger.error(f"Ошибка получения следующего номера аккаунта: {e}")
            return 1

    def get_account(self, name: str) -> Optional[Dict[str, Any]]:
        """Получить аккаунт по имени"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            cursor.execute('SELECT * FROM accounts WHERE name = ?', (name,))
            row = cursor.fetchone()

            conn.close()

            if row:
                return dict(row)
            return None

        except Exception as e:
            self.logger.error(f"Ошибка получения аккаунта {name}: {e}")
            raise

    def get_account_by_address(self, eth_address: str) -> Optional[Dict[str, Any]]:
        """Получить аккаунт по ETH адресу"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            # Приводим к нижнему регистру для сравнения
            cursor.execute(
                'SELECT * FROM accounts WHERE LOWER(eth_address) = LOWER(?)',
                (eth_address,)
            )
            row = cursor.fetchone()

            conn.close()

            if row:
                return dict(row)
            return None

        except Exception as e:
            self.logger.error(f"Ошибка получения аккаунта по адресу {eth_address}: {e}")
            raise

    def get_all_accounts(self) -> List[Dict[str, Any]]:
        """Получить все аккаунты"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            cursor.execute('SELECT * FROM accounts ORDER BY name')
            rows = cursor.fetchall()

            conn.close()

            return [dict(row) for row in rows]

        except Exception as e:
            self.logger.error(f"Ошибка получения всех аккаунтов: {e}")
            raise

    def get_registered_accounts(self) -> List[Dict[str, Any]]:
        """Получить только зарегистрированные аккаунты"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            cursor.execute(
                'SELECT * FROM accounts WHERE is_registered = 1 ORDER BY name'
            )
            rows = cursor.fetchall()

            conn.close()

            return [dict(row) for row in rows]

        except Exception as e:
            self.logger.error(f"Ошибка получения зарегистрированных аккаунтов: {e}")
            raise

    def get_registered_accounts_without_deposit(self) -> List[Dict[str, Any]]:
        """Получить зарегистрированные аккаунты без депозита (deposited_amount = 0 или NULL)"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            cursor.execute(
                'SELECT * FROM accounts WHERE is_registered = 1 AND (deposited_amount IS NULL OR deposited_amount = 0) ORDER BY name'
            )
            rows = cursor.fetchall()

            conn.close()

            return [dict(row) for row in rows]

        except Exception as e:
            self.logger.error(f"Ошибка получения аккаунтов без депозита: {e}")
            raise

    def update_jwt(
        self,
        name: str,
        jwt_token: str,
        jwt_expires_at: str,
        session_id: Optional[str] = None
    ):
        """Обновить JWT токен аккаунта"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            cursor = conn.cursor()

            cursor.execute('''
                UPDATE accounts SET
                    jwt_token = ?,
                    jwt_expires_at = ?,
                    session_id = COALESCE(?, session_id),
                    updated_at = CURRENT_TIMESTAMP
                WHERE name = ?
            ''', (jwt_token, jwt_expires_at, session_id, name))

            conn.commit()
            conn.close()

            self.logger.debug(f"JWT обновлен для аккаунта {name}")

        except Exception as e:
            self.logger.error(f"Ошибка обновления JWT для {name}: {e}")
            raise

    def update_cloudflare_cookies(
        self,
        name: str,
        cf_clearance: Optional[str] = None,
        cf_clearance_expires_at: Optional[str] = None,
        cfbm_cookie: Optional[str] = None,
        cfbm_expires_at: Optional[str] = None,
        cfuvid_cookie: Optional[str] = None,
        cf_user_agent: Optional[str] = None  # FIX: Добавляем user-agent
    ):
        """Обновить Cloudflare cookies аккаунта"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            cursor = conn.cursor()

            cursor.execute('''
                UPDATE accounts SET
                    cf_clearance = COALESCE(?, cf_clearance),
                    cf_clearance_expires_at = COALESCE(?, cf_clearance_expires_at),
                    cfbm_cookie = COALESCE(?, cfbm_cookie),
                    cfbm_expires_at = COALESCE(?, cfbm_expires_at),
                    cfuvid_cookie = COALESCE(?, cfuvid_cookie),
                    cf_user_agent = COALESCE(?, cf_user_agent),
                    updated_at = CURRENT_TIMESTAMP
                WHERE name = ?
            ''', (
                cf_clearance, cf_clearance_expires_at,
                cfbm_cookie, cfbm_expires_at, cfuvid_cookie,
                cf_user_agent,
                name
            ))

            conn.commit()
            conn.close()

            self.logger.debug(f"Cloudflare cookies обновлены для аккаунта {name}")

        except Exception as e:
            self.logger.error(f"Ошибка обновления CF cookies для {name}: {e}")
            raise

    def mark_as_registered(self, name: str, referral_code: Optional[str] = None):
        """Отметить аккаунт как зарегистрированный"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            cursor = conn.cursor()

            cursor.execute('''
                UPDATE accounts SET
                    is_registered = 1,
                    referral_applied = CASE WHEN ? IS NOT NULL THEN 1 ELSE referral_applied END,
                    referral_code = COALESCE(?, referral_code),
                    registered_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE name = ?
            ''', (referral_code, referral_code, name))

            conn.commit()
            conn.close()

            self.logger.debug(f"Аккаунт {name} отмечен как зарегистрированный")

        except Exception as e:
            self.logger.error(f"Ошибка отметки регистрации для {name}: {e}")
            raise

    def update_deposit(self, name: str, amount: float):
        """Обновить информацию о депозите"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            cursor = conn.cursor()

            cursor.execute('''
                UPDATE accounts SET
                    deposited_amount = deposited_amount + ?,
                    last_deposit_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE name = ?
            ''', (amount, name))

            conn.commit()
            conn.close()

            self.logger.debug(f"Депозит ${amount} записан для аккаунта {name}")

        except Exception as e:
            self.logger.error(f"Ошибка записи депозита для {name}: {e}")
            raise

    # =========================================================================
    # Методы для работы с приватными ключами
    # =========================================================================

    def save_private_key(
        self,
        eth_private_key: str,
        eth_address: Optional[str] = None,
        proxy: Optional[str] = None,
        is_onboarded: int = 0,
        account_name: Optional[str] = None
    ) -> int:
        """Сохранить приватный ключ"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            cursor = conn.cursor()

            cursor.execute('''
                INSERT OR REPLACE INTO private_keys (
                    eth_private_key, eth_address, proxy, is_onboarded, account_name
                ) VALUES (?, ?, ?, ?, ?)
            ''', (eth_private_key, eth_address, proxy, is_onboarded, account_name))

            record_id = cursor.lastrowid

            conn.commit()
            conn.close()

            return record_id if record_id is not None else 0

        except Exception as e:
            self.logger.error(f"Ошибка сохранения приватного ключа: {e}")
            raise

    def get_unonboarded_keys(self) -> List[Dict[str, Any]]:
        """Получить незарегистрированные ключи"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            cursor.execute(
                'SELECT * FROM private_keys WHERE is_onboarded = 0'
            )
            rows = cursor.fetchall()

            conn.close()

            return [dict(row) for row in rows]

        except Exception as e:
            self.logger.error(f"Ошибка получения незарегистрированных ключей: {e}")
            raise

    def mark_key_as_onboarded(self, eth_private_key: str, account_name: str):
        """Отметить ключ как зарегистрированный"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            cursor = conn.cursor()

            cursor.execute('''
                UPDATE private_keys SET
                    is_onboarded = 1,
                    account_name = ?
                WHERE eth_private_key = ?
            ''', (account_name, eth_private_key))

            conn.commit()
            conn.close()

        except Exception as e:
            self.logger.error(f"Ошибка отметки ключа как зарегистрированного: {e}")
            raise

    def sync_private_keys_from_file(
        self,
        private_keys_file: str,
        proxies_file: str
    ) -> Dict[str, int]:
        """
        Синхронизирует приватные ключи из файла с БД.

        Returns:
            Статистика синхронизации: {'total': N, 'new': N, 'existing': N}
        """
        from eth_account import Account

        stats = {'total': 0, 'new': 0, 'existing': 0}

        # Читаем приватные ключи
        try:
            with open(private_keys_file, 'r') as f:
                private_keys = []
                for line in f:
                    cleaned_line = strip_inline_comment(line.strip())
                    if cleaned_line and not cleaned_line.startswith('#'):
                        private_keys.append(cleaned_line)
        except FileNotFoundError:
            self.logger.warning(f"Файл {private_keys_file} не найден")
            return stats

        # Читаем прокси
        proxies = []
        try:
            with open(proxies_file, 'r') as f:
                for line in f:
                    cleaned_line = strip_inline_comment(line.strip())
                    if cleaned_line and not cleaned_line.startswith('#'):
                        proxies.append(cleaned_line)
        except FileNotFoundError:
            self.logger.debug(f"Файл прокси {proxies_file} не найден")

        stats['total'] = len(private_keys)

        for idx, pk in enumerate(private_keys):
            # Добавляем 0x если нет
            if not pk.startswith('0x'):
                pk = '0x' + pk

            # Получаем адрес из приватного ключа
            try:
                account = Account.from_key(pk)
                eth_address = account.address
            except Exception as e:
                self.logger.error(f"Невалидный приватный ключ #{idx + 1}: {e}")
                continue

            # Получаем прокси (циклически если их меньше) и нормализуем
            raw_proxy = proxies[idx % len(proxies)] if proxies else None
            proxy = normalize_proxy(raw_proxy) if raw_proxy else None

            # Проверяем существование в БД
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            cursor = conn.cursor()
            cursor.execute(
                'SELECT id FROM private_keys WHERE eth_private_key = ?',
                (pk,)
            )
            existing = cursor.fetchone()
            conn.close()

            if existing:
                stats['existing'] += 1
            else:
                self.save_private_key(
                    eth_private_key=pk,
                    eth_address=eth_address,
                    proxy=proxy,
                    is_onboarded=0
                )
                stats['new'] += 1

        return stats

    # =========================================================================
    # Методы для работы с ордерами
    # =========================================================================

    def save_order(
        self,
        account_name: str,
        market: str,
        side: str,
        order_type: str,
        amount: float,
        price: Optional[float] = None,
        rfq_id: Optional[str] = None,
        quote_id: Optional[str] = None,
        status: str = "pending",
        is_reduce_only: int = 0
    ) -> int:
        """Сохранить ордер"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            cursor = conn.cursor()

            cursor.execute('''
                INSERT INTO orders (
                    account_name, market, side, order_type,
                    amount, price, rfq_id, quote_id, status, is_reduce_only
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                account_name, market, side, order_type,
                amount, price, rfq_id, quote_id, status, is_reduce_only
            ))

            record_id = cursor.lastrowid

            conn.commit()
            conn.close()

            return record_id if record_id is not None else 0

        except Exception as e:
            self.logger.error(f"Ошибка сохранения ордера: {e}")
            raise

    def save_position(
        self,
        account_name: str,
        market: str,
        side: str,
        size: float,
        entry_price: float,
        exit_price: Optional[float] = None,
        pnl: Optional[float] = None,
        close_reason: Optional[str] = None
    ) -> int:
        """Сохранить позицию"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            cursor = conn.cursor()

            if exit_price is not None:
                cursor.execute('''
                    INSERT INTO positions (
                        account_name, market, side, size, entry_price,
                        exit_price, pnl, closed_at, close_reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?)
                ''', (
                    account_name, market, side, size, entry_price,
                    exit_price, pnl, close_reason
                ))
            else:
                cursor.execute('''
                    INSERT INTO positions (
                        account_name, market, side, size, entry_price
                    ) VALUES (?, ?, ?, ?, ?)
                ''', (account_name, market, side, size, entry_price))

            record_id = cursor.lastrowid

            conn.commit()
            conn.close()

            return record_id if record_id is not None else 0

        except Exception as e:
            self.logger.error(f"Ошибка сохранения позиции: {e}")
            raise

    def get_statistics(self, days: int = 7) -> List[Dict[str, Any]]:
        """Получить статистику за период"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            cursor.execute('''
                SELECT * FROM statistics
                WHERE date >= date('now', '-' || ? || ' days')
                ORDER BY date DESC
            ''', (days,))

            rows = cursor.fetchall()
            conn.close()

            return [dict(row) for row in rows]

        except Exception as e:
            self.logger.error(f"Ошибка получения статистики: {e}")
            raise

    def clear_all_data(self):
        """Очистить все данные из БД (для тестирования)"""
        try:
            conn = sqlite3.connect(self.db_path, timeout=self.timeout)
            cursor = conn.cursor()

            cursor.execute('DELETE FROM orders')
            cursor.execute('DELETE FROM positions')
            cursor.execute('DELETE FROM statistics')

            conn.commit()
            conn.close()

            self.logger.warning("Все данные очищены из БД")

        except Exception as e:
            self.logger.error(f"Ошибка очистки данных: {e}")
            raise
