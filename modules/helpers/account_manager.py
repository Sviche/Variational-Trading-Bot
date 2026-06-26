"""
Account Manager - Загрузка и управление аккаунтами

Адаптировано из Extended-bot для Variational Protocol
"""

import os
import re
from typing import List, Dict, Any, Optional, Tuple
from pathlib import Path
from eth_account import Account

from modules.core.logger import setup_logger
from modules.core.constants import PATHS
from modules.data.database import DatabaseManager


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
    - socks5://user:pass@host:port
    
    Returns:
        Прокси в формате http://user:pass@host:port
    """
    if not proxy:
        return ""
    
    proxy = strip_inline_comment(proxy)
    if not proxy:
        return ""
    
    # Уже в правильном формате
    if proxy.startswith('http://') or proxy.startswith('https://'):
        return proxy
    
    if proxy.startswith('socks'):
        # socks5://user:pass@host:port - оставляем как есть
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
        # host:port без авторизации
        return f"http://{parts[0]}:{parts[1]}"
    
    # Не удалось распарсить - возвращаем как есть с http://
    return f"http://{proxy}"


class AccountManager:
    """
    Менеджер аккаунтов для загрузки из файлов и БД.

    Features:
    - Загрузка приватных ключей из файла
    - Сопоставление ключей с прокси
    - Синхронизация с БД
    - Валидация ключей
    """

    def __init__(
        self,
        db: DatabaseManager,
        logger=None
    ):
        """
        Инициализация менеджера.

        Args:
            db: Менеджер базы данных
            logger: Логгер
        """
        self.db = db
        self.logger = logger or setup_logger()

    def load_from_files(
        self,
        private_keys_file: Optional[str] = None,
        proxies_file: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Загрузить аккаунты из файлов.

        Args:
            private_keys_file: Путь к файлу с приватными ключами
            proxies_file: Путь к файлу с прокси

        Returns:
            Список словарей с данными аккаунтов
        """
        pk_path = private_keys_file or PATHS['private_keys']
        proxy_path = proxies_file or PATHS['proxies']

        accounts = []

        # Загружаем приватные ключи
        private_keys = self._load_lines_from_file(pk_path)
        if not private_keys:
            self.logger.error(f"No private keys found in {pk_path}")
            return accounts

        # Загружаем прокси
        proxies = self._load_lines_from_file(proxy_path)

        self.logger.info(
            f"Loaded {len(private_keys)} keys, {len(proxies)} proxies"
        )

        # Сопоставляем ключи с прокси
        for idx, pk in enumerate(private_keys):
            # Нормализуем приватный ключ
            if not pk.startswith('0x'):
                pk = '0x' + pk

            # Валидация ключа
            try:
                account_obj = Account.from_key(pk)
                eth_address = account_obj.address
            except Exception as e:
                self.logger.error(f"Invalid private key #{idx + 1}: {e}")
                continue

            # Назначаем прокси (циклически) и нормализуем формат
            raw_proxy = proxies[idx % len(proxies)] if proxies else None
            proxy = normalize_proxy(raw_proxy) if raw_proxy else None

            accounts.append({
                'index': idx + 1,
                'eth_private_key': pk,
                'eth_address': eth_address,
                'proxy': proxy,
                'name': f"account_{idx + 1:04d}"
            })

        return accounts

    def _load_lines_from_file(self, filepath: str) -> List[str]:
        """Загрузить строки из файла"""
        lines = []

        try:
            # Создаем директорию если не существует
            Path(filepath).parent.mkdir(parents=True, exist_ok=True)

            if not os.path.exists(filepath):
                self.logger.warning(f"File not found: {filepath}")
                return lines

            with open(filepath, 'r', encoding='utf-8') as f:
                for line in f:
                    line = strip_inline_comment(line.strip())
                    # Пропускаем пустые строки и комментарии
                    if line and not line.startswith('#'):
                        lines.append(line)

        except Exception as e:
            self.logger.error(f"Error reading file {filepath}: {e}")

        return lines

    def sync_to_database(
        self,
        accounts: Optional[List[Dict[str, Any]]] = None
    ) -> Dict[str, int]:
        """
        Синхронизировать аккаунты с БД.

        Args:
            accounts: Список аккаунтов (если None - загружаем из файлов)

        Returns:
            Статистика: {'total': N, 'new': N, 'updated': N}
        """
        if accounts is None:
            accounts = self.load_from_files()

        stats = {'total': len(accounts), 'new': 0, 'updated': 0}

        for acc in accounts:
            # Проверяем существование в БД
            existing = self.db.get_account_by_address(acc['eth_address'])

            if existing:
                # Обновляем прокси если изменился
                if existing.get('proxy') != acc.get('proxy'):
                    self.db.save_account(
                        name=existing['name'],
                        proxy=acc.get('proxy')
                    )
                stats['updated'] += 1
            else:
                # Создаем новый
                self.db.save_account(
                    name=acc['name'],
                    eth_address=acc['eth_address'],
                    eth_private_key=acc['eth_private_key'],
                    proxy=acc.get('proxy'),
                    is_registered=0
                )
                stats['new'] += 1

        self.logger.info(
            f"Database sync complete | total={stats['total']} | "
            f"new={stats['new']} | updated={stats['updated']}"
        )

        return stats

    def get_registered_accounts(self) -> List[Dict[str, Any]]:
        """Получить все зарегистрированные аккаунты из БД"""
        return self.db.get_registered_accounts()

    def get_unregistered_accounts(self) -> List[Dict[str, Any]]:
        """Получить незарегистрированные аккаунты"""
        # Синхронизируем файлы с БД
        self.sync_to_database()

        # Получаем все аккаунты из БД
        all_accounts = self.db.get_all_accounts()

        # Фильтруем незарегистрированные
        return [acc for acc in all_accounts if not acc.get('is_registered')]

    def get_accounts_needing_jwt_refresh(
        self,
        hours_before_expiry: int = 24
    ) -> List[Dict[str, Any]]:
        """
        Получить аккаунты с истекающим JWT.

        Args:
            hours_before_expiry: За сколько часов до истечения считать

        Returns:
            Список аккаунтов требующих обновления JWT
        """
        from datetime import datetime, timedelta

        threshold = datetime.now() + timedelta(hours=hours_before_expiry)

        accounts = self.db.get_registered_accounts()
        needing_refresh = []

        for acc in accounts:
            jwt_expires = acc.get('jwt_expires_at')
            if jwt_expires:
                try:
                    expires_dt = datetime.fromisoformat(jwt_expires)
                    if expires_dt < threshold:
                        needing_refresh.append(acc)
                except:
                    # Если не удалось распарсить дату - нужно обновить
                    needing_refresh.append(acc)
            else:
                # Нет информации о истечении - нужно обновить
                needing_refresh.append(acc)

        return needing_refresh

    def validate_account(self, eth_private_key: str) -> Tuple[bool, str, str]:
        """
        Валидация приватного ключа.

        Args:
            eth_private_key: Приватный ключ

        Returns:
            Tuple[is_valid, eth_address, error_message]
        """
        try:
            if not eth_private_key.startswith('0x'):
                eth_private_key = '0x' + eth_private_key

            account = Account.from_key(eth_private_key)
            return True, account.address, ""

        except Exception as e:
            return False, "", str(e)

    def get_account_count(self) -> Dict[str, int]:
        """Получить статистику по аккаунтам"""
        all_accounts = self.db.get_all_accounts()
        registered = [a for a in all_accounts if a.get('is_registered')]

        return {
            'total': len(all_accounts),
            'registered': len(registered),
            'unregistered': len(all_accounts) - len(registered)
        }
