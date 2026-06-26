"""
Variational Client - REST API клиент для Variational Protocol

Реализует:
- SIWE (Sign-In with Ethereum) авторизацию
- Cloudflare cookies management (per-account)
- Quote-based (RFQ) ордера
- Позиции и балансы
- EIP-712 Permit для gasless депозитов
"""

import asyncio
import hashlib
import random
from typing import Optional, Dict, Any, List, Tuple
from datetime import datetime, timedelta

from curl_cffi.requests import AsyncSession
from curl_cffi import CurlError
from eth_account import Account
from eth_account.messages import encode_defunct, encode_typed_data
import json

from modules.core.logger import setup_logger
from modules.core.constants import (
    BASE_URL,
    PRICE_API_URL,
    CHAIN_ID,
    USDC_CONTRACT,
    SETTLEMENT_POOL_CONTRACT,
    USDC_PERMIT_DOMAIN,
    JWT_CONFIG,
    HTTP_TIMEOUT_SETTINGS
)


# === Генерация реалистичных уникальных User-Agents ===

# Операционные системы с вариациями
OS_VARIANTS = [
    # Windows 10 варианты
    "Windows NT 10.0; Win64; x64",
    "Windows NT 10.0; WOW64",
    # Windows 11 (определяется по версии Chrome > 109)
    "Windows NT 10.0; Win64; x64",
    # macOS варианты (10.14 Mojave до 14.x Sonoma)
    "Macintosh; Intel Mac OS X 10_14_6",
    "Macintosh; Intel Mac OS X 10_15_7",
    "Macintosh; Intel Mac OS X 11_6_8",
    "Macintosh; Intel Mac OS X 12_6_9",
    "Macintosh; Intel Mac OS X 13_5_2",
    "Macintosh; Intel Mac OS X 14_2_1",
    # Linux варианты
    "X11; Linux x86_64",
    "X11; Ubuntu; Linux x86_64",
]

# Chrome версии с полным форматом (major.minor.build.patch)
CHROME_VERSIONS = [
    ("120", "0", "6099", "216"),
    ("121", "0", "6167", "85"),
    ("122", "0", "6261", "94"),
    ("123", "0", "6312", "86"),
    ("124", "0", "6367", "118"),
    ("125", "0", "6422", "112"),
    ("126", "0", "6478", "126"),
    ("127", "0", "6533", "99"),
    ("128", "0", "6613", "84"),
    ("129", "0", "6668", "70"),
    ("130", "0", "6723", "58"),
    ("131", "0", "6778", "85"),
    ("132", "0", "6834", "83"),
]

# Firefox версии
FIREFOX_VERSIONS = [
    "115.0", "116.0", "117.0", "118.0", "119.0", "120.0",
    "121.0", "122.0", "123.0", "124.0", "125.0", "126.0",
    "127.0", "128.0", "129.0", "130.0", "131.0", "132.0"
]

# Safari версии (с WebKit версией)
SAFARI_VERSIONS = [
    ("605.1.15", "17.0"),
    ("605.1.15", "17.1"),
    ("605.1.15", "17.2"),
    ("605.1.15", "17.3"),
    ("605.1.15", "17.4"),
    ("605.1.15", "16.6"),
    ("605.1.15", "16.5"),
]


def generate_unique_user_agent(seed: str) -> str:
    """
    Генерирует уникальный, но стабильный User-Agent для аккаунта.
    
    Включает вариации:
    - Разные браузеры (Chrome, Firefox, Safari, Edge)
    - Разные ОС (Windows 10/11, macOS разных версий, Linux)
    - Разные версии браузеров с реалистичными build номерами
    
    Args:
        seed: Строка для инициализации (обычно eth_address)
        
    Returns:
        Уникальный User-Agent строка
    """
    # Создаем хэш от seed для стабильной рандомизации
    hash_bytes = hashlib.sha256(seed.lower().encode()).digest()
    hash_int = int.from_bytes(hash_bytes[:8], 'big')
    
    # Инициализируем генератор с seed для стабильности
    rng = random.Random(hash_int)
    
    # Выбираем тип браузера (взвешенно - Chrome самый популярный)
    browser_weights = [
        ("chrome", 45),
        ("firefox", 20),
        ("safari", 15),
        ("edge", 15),
        ("chrome_mobile", 5),
    ]
    
    total_weight = sum(w for _, w in browser_weights)
    roll = rng.randint(1, total_weight)
    cumulative = 0
    browser_type = "chrome"
    for browser, weight in browser_weights:
        cumulative += weight
        if roll <= cumulative:
            browser_type = browser
            break
    
    if browser_type == "chrome":
        os_platform = rng.choice(OS_VARIANTS)
        chrome_v = rng.choice(CHROME_VERSIONS)
        # Немного варьируем patch версию
        patch = str(int(chrome_v[3]) + rng.randint(-20, 20))
        if int(patch) < 0:
            patch = chrome_v[3]
        return (
            f"Mozilla/5.0 ({os_platform}) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{chrome_v[0]}.{chrome_v[1]}.{chrome_v[2]}.{patch} Safari/537.36"
        )
    
    elif browser_type == "firefox":
        # Firefox на разных ОС
        os_choices = [
            "Windows NT 10.0; Win64; x64; rv:{rv}",
            "Windows NT 10.0; WOW64; rv:{rv}",
            "Macintosh; Intel Mac OS X 10.15; rv:{rv}",
            "Macintosh; Intel Mac OS X 14.0; rv:{rv}",
            "X11; Linux x86_64; rv:{rv}",
            "X11; Ubuntu; Linux x86_64; rv:{rv}",
        ]
        ff_version = rng.choice(FIREFOX_VERSIONS)
        rv = ff_version.split('.')[0] + ".0"
        os_str = rng.choice(os_choices).format(rv=rv)
        return f"Mozilla/5.0 ({os_str}) Gecko/20100101 Firefox/{ff_version}"
    
    elif browser_type == "safari":
        # Safari только на macOS
        mac_versions = [
            "Macintosh; Intel Mac OS X 10_15_7",
            "Macintosh; Intel Mac OS X 11_6_8",
            "Macintosh; Intel Mac OS X 12_6",
            "Macintosh; Intel Mac OS X 13_5",
            "Macintosh; Intel Mac OS X 14_2",
        ]
        mac_os = rng.choice(mac_versions)
        webkit_v, safari_v = rng.choice(SAFARI_VERSIONS)
        return (
            f"Mozilla/5.0 ({mac_os}) AppleWebKit/{webkit_v} "
            f"(KHTML, like Gecko) Version/{safari_v} Safari/{webkit_v}"
        )
    
    elif browser_type == "edge":
        # Edge на Windows (на базе Chromium)
        os_platform = rng.choice([
            "Windows NT 10.0; Win64; x64",
            "Windows NT 10.0; WOW64",
        ])
        chrome_v = rng.choice(CHROME_VERSIONS)
        # Edge версия обычно совпадает с Chrome major
        edge_major = chrome_v[0]
        edge_build = str(rng.randint(1000, 2500))
        return (
            f"Mozilla/5.0 ({os_platform}) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{chrome_v[0]}.{chrome_v[1]}.{chrome_v[2]}.{chrome_v[3]} "
            f"Safari/537.36 Edg/{edge_major}.0.{edge_build}.{rng.randint(10, 99)}"
        )
    
    elif browser_type == "chrome_mobile":
        # Chrome на Android
        android_versions = ["10", "11", "12", "13", "14"]
        device_models = [
            "SM-G991B", "SM-G998B", "SM-S901B", "SM-S908B",  # Samsung
            "Pixel 6", "Pixel 7", "Pixel 8",  # Google
            "M2102J20SG", "2201116SG",  # Xiaomi
            "CPH2247", "CPH2451",  # OPPO
        ]
        android_v = rng.choice(android_versions)
        device = rng.choice(device_models)
        chrome_v = rng.choice(CHROME_VERSIONS)
        return (
            f"Mozilla/5.0 (Linux; Android {android_v}; {device}) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{chrome_v[0]}.{chrome_v[1]}.{chrome_v[2]}.{chrome_v[3]} Mobile Safari/537.36"
        )
    
    # Fallback - Chrome
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.6778.85 Safari/537.36"
    )


class VariationalClient:
    """
    Асинхронный клиент для Variational Protocol REST API.

    Особенности:
    - Каждый инстанс привязан к одному аккаунту
    - Cookies хранятся per-account для изоляции сессий
    - Автоматическое обновление JWT при истечении
    - Поддержка прокси

    Usage:
        client = VariationalClient(
            eth_private_key="0x...",
            proxy="http://user:pass@ip:port"
        )
        await client.login()
        quote = await client.get_quote("WLD", 100)
        await client.accept_quote(quote['quote_id'], "buy")
    """

    def __init__(
        self,
        eth_private_key: str,
        proxy: Optional[str] = None,
        logger=None,
        jwt_token: Optional[str] = None,
        jwt_expires_at: Optional[datetime] = None,
        cf_clearance: Optional[str] = None,
        cfbm_cookie: Optional[str] = None,
        cfuvid_cookie: Optional[str] = None,
        cf_user_agent: Optional[str] = None
    ):
        """
        Инициализация клиента.

        Args:
            eth_private_key: Приватный ключ ETH
            proxy: Прокси (формат: http://user:pass@ip:port)
            logger: Логгер
            jwt_token: Существующий JWT токен
            jwt_expires_at: Время истечения JWT
            cf_clearance: Cloudflare clearance cookie
            cfbm_cookie: Cloudflare __cf_bm cookie
            cfuvid_cookie: Cloudflare __cfuvid cookie
            cf_user_agent: User-Agent из Capsolver (критично для Cloudflare fingerprint!)
        """
        # Нормализуем приватный ключ
        if not eth_private_key.startswith('0x'):
            eth_private_key = '0x' + eth_private_key

        self.eth_private_key = eth_private_key
        self.account = Account.from_key(eth_private_key)
        self.eth_address = self.account.address
        self.proxy = proxy
        self.logger = logger or setup_logger()

        # JWT авторизация
        self.jwt_token = jwt_token
        self.jwt_expires_at = jwt_expires_at
        self.session_id: Optional[str] = None

        # Cloudflare cookies (per-account)
        self.cf_clearance = cf_clearance
        self.cf_clearance_expires_at: Optional[datetime] = None
        self.cfbm_cookie = cfbm_cookie
        self.cfbm_expires_at: Optional[datetime] = None
        self.cfuvid_cookie = cfuvid_cookie
        
        # User-Agent из Capsolver (критично для Cloudflare fingerprint!)
        # ВАЖНО: Должен быть уникальным для каждого аккаунта и совпадать с тем,
        # что использовался при решении капчи!
        self.cf_user_agent: Optional[str] = cf_user_agent

        # HTTP session (curl_cffi с TLS fingerprinting для обхода Cloudflare)
        self._session: Optional[AsyncSession] = None

    @property
    def is_authenticated(self) -> bool:
        """Проверка авторизации"""
        if not self.jwt_token:
            return False
        if self.jwt_expires_at and datetime.now() >= self.jwt_expires_at:
            return False
        return True

    async def _get_session(self) -> AsyncSession:
        """
        Получить или создать HTTP сессию с TLS fingerprinting.
        
        Используем curl_cffi с impersonate="chrome131" для имитации
        реального браузера (JA3/JA4 fingerprint). Это критично для
        обхода Cloudflare bot detection.
        """
        if self._session is None:
            # Формируем proxies dict для curl_cffi
            proxies = None
            if self.proxy:
                proxies = {
                    "http": self.proxy,
                    "https": self.proxy
                }
            
            self._session = AsyncSession(
                impersonate="chrome131",  # TLS fingerprint как Chrome 131
                verify=False,             # Отключаем SSL verification
                timeout=HTTP_TIMEOUT_SETTINGS['total_timeout'],     # Общий таймаут (60 сек для прокси)
                proxies=proxies           # Прокси на уровне сессии
            )
        return self._session

    async def close(self):
        """Закрыть HTTP сессию"""
        if self._session:
            await self._session.close()
            self._session = None

    def _get_user_agent(self) -> str:
        """
        Получить User-Agent для запросов.
        
        Приоритет:
        1. User-Agent из Capsolver (если получен при решении капчи)
        2. Сгенерированный уникальный User-Agent на основе eth_address
        
        КРИТИЧНО: User-Agent должен быть одинаковым для всех запросов аккаунта!
        """
        if self.cf_user_agent:
            return self.cf_user_agent
        
        # Генерируем уникальный User-Agent на основе eth_address
        # и сохраняем его для последующих запросов
        self.cf_user_agent = generate_unique_user_agent(self.eth_address)
        return self.cf_user_agent

    def _get_headers(self) -> Dict[str, str]:
        """Сформировать заголовки для запросов"""
        # Используем User-Agent уникальный для этого аккаунта (критично для Cloudflare!)
        user_agent = self._get_user_agent()
        
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "vr-connected-address": self.eth_address,
            "User-Agent": user_agent,
            "Origin": "https://omni.variational.io",
            "Referer": "https://omni.variational.io/"
        }
        return headers

    def _get_cookies(self) -> Dict[str, str]:
        """Сформировать cookies для запросов"""
        cookies = {
            "vr-connected-address": self.eth_address
        }
        if self.jwt_token:
            cookies["vr-token"] = self.jwt_token
        if self.cf_clearance:
            cookies["cf_clearance"] = self.cf_clearance
        if self.cfbm_cookie:
            cookies["__cf_bm"] = self.cfbm_cookie
        if self.cfuvid_cookie:
            cookies["__cfuvid"] = self.cfuvid_cookie

        return cookies

    async def _request(
        self,
        method: str,
        endpoint: str,
        json_data: Optional[Dict] = None,
        params: Optional[Dict] = None,
        auth_required: bool = True,
        timeout: Optional[float] = None
    ) -> Tuple[int, Dict[str, Any]]:
        """
        Выполнить HTTP запрос к API.

        Args:
            method: HTTP метод (GET, POST, etc.)
            endpoint: Эндпоинт API (без base url)
            json_data: JSON тело запроса
            params: Query параметры
            auth_required: Требуется ли авторизация
            timeout: Таймаут запроса в секундах (по умолчанию из HTTP_TIMEOUT_SETTINGS)

        Returns:
            Tuple[status_code, response_json]
        """
        if auth_required and not self.is_authenticated:
            raise Exception("Not authenticated. Call login() first.")

        session = await self._get_session()
        url = f"{BASE_URL}{endpoint}"
        headers = self._get_headers()
        cookies = self._get_cookies()

        # Определяем таймаут для этого запроса
        # ВАЖНО: передаем timeout явно в каждый запрос, иначе curl_cffi может игнорировать session timeout
        request_timeout = timeout if timeout is not None else HTTP_TIMEOUT_SETTINGS['total_timeout']

        # Логируем cookies для отладки депозита и позиций
        if endpoint.startswith('/token/nonce') or endpoint.startswith('/account/deposit') or endpoint == '/positions':
            proxy_info = f"proxy={self.proxy[:30]}..." if self.proxy else "proxy=None"
            log_method = self.logger.info if endpoint != '/positions' else self.logger.debug
            log_method(
                f"Request to {endpoint} | "
                f"{proxy_info} | "
                f"timeout={request_timeout}s | "
                f"has_cf_clearance={bool(self.cf_clearance)} | "
                f"has_cfbm={bool(self.cfbm_cookie)} | "
                f"cookies_keys={list(cookies.keys())} | "
                f"user_agent={headers.get('User-Agent', 'none')[:80]}"
            )

        try:
            # curl_cffi использует method как строку
            # КРИТИЧНО: передаем timeout явно в каждый запрос!
            response = await session.request(
                method=method,
                url=url,
                json=json_data,
                params=params,
                headers=headers,
                cookies=cookies,
                timeout=request_timeout  # Явный timeout для КАЖДОГО запроса
                # Прокси уже установлены на уровне сессии в _get_session()
            )
            
            status = response.status_code

            # Проверяем на Cloudflare challenge (403 или 503)
            if status in [403, 503]:
                text = response.text
                
                # Логируем для отладки - используем WARNING чтобы точно увидеть
                self.logger.warning(
                    f"Got {status} response | endpoint={endpoint} | "
                    f"content_type={response.headers.get('content-type', 'unknown')} | "
                    f"text_length={len(text)} | text_preview={text[:500]}"
                )
                
                # Проверяем что это ДЕЙСТВИТЕЛЬНО Cloudflare challenge
                is_cloudflare = any([
                    "cf-turnstile" in text,
                    "challenge-platform" in text,
                    "Just a moment" in text,
                    "<title>Just a moment...</title>" in text
                ])
                
                if is_cloudflare:
                    raise Exception("Cloudflare challenge detected. Need to solve captcha.")

            try:
                data = response.json()
            except:
                data = {"raw": response.text}

            if status >= 400:
                self.logger.warning(
                    f"API error | endpoint={endpoint} | status={status} | response={data}"
                )

            return status, data

        except CurlError as e:
            # Таймауты - в DEBUG, остальные ошибки - в ERROR
            error_str = str(e).lower()
            if 'timeout' in error_str or 'timed out' in error_str:
                self.logger.debug(f"HTTP timeout | endpoint={endpoint} | error={e}")
            else:
                self.logger.error(f"HTTP error | endpoint={endpoint} | error={e}")
            raise Exception(f"HTTP request failed: {e}")

    # =========================================================================
    # Авторизация
    # =========================================================================

    async def generate_siwe_message(self) -> Dict[str, Any]:
        """
        Получить SIWE сообщение для подписи.

        Returns:
            Dict с полями: message, nonce, issuedAt
        """
        # Формируем данные запроса (только address, реферальный код передается в /auth/login)
        request_data = {"address": self.eth_address}
        
        status, data = await self._request(
            method="POST",
            endpoint="/auth/generate_signing_data",
            json_data=request_data,
            auth_required=False
        )

        if status != 200:
            raise Exception(f"Failed to generate SIWE message: {data}")

        # API может вернуть message как plain text (в 'raw') или как JSON с полем 'message'
        if "raw" in data and "message" not in data:
            data["message"] = data["raw"]

        return data

    def sign_siwe_message(self, message: str) -> str:
        """
        Подписать SIWE сообщение.

        Args:
            message: SIWE сообщение для подписи

        Returns:
            Подпись в hex формате
        """
        message_encoded = encode_defunct(text=message)
        signed = self.account.sign_message(message_encoded)
        return signed.signature.hex()

    async def login(
        self, 
        cf_clearance: Optional[str] = None, 
        cf_user_agent: Optional[str] = None,
        referral_code: Optional[str] = None
    ) -> bool:
        """
        Выполнить полный процесс авторизации.

        Args:
            cf_clearance: Cloudflare clearance cookie (если уже есть)
            cf_user_agent: User-Agent из Capsolver (критично для Cloudflare!)
            referral_code: Реферальный код (для новых аккаунтов)

        Returns:
            True если авторизация успешна
        """
        try:
            if cf_clearance:
                self.cf_clearance = cf_clearance
            if cf_user_agent:
                self.cf_user_agent = cf_user_agent

            # 1. Получаем SIWE сообщение (реферальный код не нужен в generate_signing_data)
            siwe_data = await self.generate_siwe_message()
            self.logger.debug(f"SIWE response: {siwe_data}")
            message = siwe_data.get("message")

            if not message:
                raise Exception(f"No message in SIWE response: {siwe_data}")

            self.logger.debug(f"Got SIWE message | address={self.eth_address[:10]}...")

            # 2. Подписываем сообщение
            signature = self.sign_siwe_message(message)
            # Убираем 0x префикс если есть (API ожидает без него)
            if signature.startswith("0x"):
                signature = signature[2:]
            self.logger.debug(f"SIWE message signed")

            # 3. Логин с подписью
            # ВАЖНО: Реферальный код передается в /auth/login
            login_data = {
                "address": self.eth_address,
                "signed_message": signature
            }
            
            # Добавляем реферальный код если указан (как в браузере)
            if referral_code:
                login_data["code"] = referral_code
                self.logger.debug(f"Including referral code in login: {referral_code}")
            
            status, data = await self._request(
                method="POST",
                endpoint="/auth/login",
                json_data=login_data,
                auth_required=False
            )

            # Если аккаунт уже привязан к другому реферальному коду - пробуем без кода
            if status == 400 and referral_code:
                error_msg = data.get("error_message", "")
                if "Referee is already associated with a different referral code" in error_msg:
                    self.logger.warning(
                        f"Account already has referral code, retrying without code | "
                        f"address={self.eth_address[:10]}..."
                    )
                    # Убираем реферальный код и пробуем еще раз
                    login_data.pop("code", None)
                    status, data = await self._request(
                        method="POST",
                        endpoint="/auth/login",
                        json_data=login_data,
                        auth_required=False
                    )

            if status != 200:
                error_message = str(
                    data.get("error_message")
                    or data.get("message")
                    or data.get("raw")
                    or data
                )
                if (
                    status == 400
                    and not referral_code
                    and "no existing referral code found for this user" in error_message.lower()
                ):
                    raise Exception(
                        "Login failed: this wallet appears to require a referral code for first login. "
                        "Set REFERRAL_CODE in settings.py for new accounts."
                    )
                raise Exception(f"Login failed: {data}")

            # Извлекаем JWT из ответа
            self.jwt_token = data.get("token") or data.get("jwt")

            # Если токен не в ответе - ищем в cookies (set-cookie)
            if not self.jwt_token:
                self.logger.warning("JWT not in response body, check cookies")

            # Устанавливаем время истечения
            self.jwt_expires_at = datetime.now() + timedelta(
                days=JWT_CONFIG['lifetime_days']
            )

            self.logger.success(
                f"Login successful | address={self.eth_address[:10]}... | "
                f"expires={self.jwt_expires_at}"
            )

            return True

        except Exception as e:
            self.logger.error(f"Login failed | address={self.eth_address[:10]}... | error={e}")
            return False

    async def set_cookies_from_response(self, cookies: Dict[str, str]):
        """
        Установить cookies из ответа сервера.

        Args:
            cookies: Словарь cookies
        """
        if "vr-token" in cookies:
            self.jwt_token = cookies["vr-token"]
            self.jwt_expires_at = datetime.now() + timedelta(
                days=JWT_CONFIG['lifetime_days']
            )
        if "cf_clearance" in cookies:
            self.cf_clearance = cookies["cf_clearance"]
            # cf_clearance обычно валиден 30 мин - 24 часа
            self.cf_clearance_expires_at = datetime.now() + timedelta(hours=1)
        if "__cf_bm" in cookies:
            self.cfbm_cookie = cookies["__cf_bm"]
            self.cfbm_expires_at = datetime.now() + timedelta(minutes=30)
        if "__cfuvid" in cookies:
            self.cfuvid_cookie = cookies["__cfuvid"]

    # =========================================================================
    # Account Info
    # =========================================================================

    async def get_account_info(self) -> Dict[str, Any]:
        """Получить информацию об аккаунте"""
        status, data = await self._request(
            method="GET",
            endpoint=f"/auth/company/{self.eth_address}"
        )

        if status != 200:
            raise Exception(f"Failed to get account info: {data}")

        return data

    async def get_balance(self) -> Dict[str, Any]:
        """Получить балансы аккаунта"""
        primary_error = None

        try:
            status, data = await self._request(
                method="GET",
                endpoint="/account/balance"
            )

            if status == 200:
                return data

            primary_error = Exception(f"Failed to get balance: {data}")
        except Exception as e:
            primary_error = e
            self.logger.warning(
                f"Primary balance endpoint unavailable, trying /portfolio fallback | error={e}"
            )

        status, data = await self._request(
            method="GET",
            endpoint="/portfolio"
        )

        if status != 200:
            if primary_error:
                raise Exception(
                    f"Failed to get balance via /account/balance ({primary_error}) "
                    f"and /portfolio ({data})"
                )
            raise Exception(f"Failed to get balance: {data}")

        return self._normalize_portfolio_balance(data)

    async def get_positions(self, force_reauth: bool = False) -> List[Dict[str, Any]]:
        """
        Получить открытые позиции.

        Args:
            force_reauth: Не используется (оставлено для обратной совместимости)

        Returns:
            Список открытых позиций
        """
        from modules.core.constants import RETRY_SETTINGS

        max_retries = RETRY_SETTINGS.get('max_retries', 3)
        base_delay = RETRY_SETTINGS.get('base_delay', 1.0)

        proxy_info = f"proxy={self.proxy[:50]}..." if self.proxy else "proxy=None"
        self.logger.debug(
            f"Getting positions | {proxy_info} | "
            f"authenticated={self.is_authenticated} | "
            f"has_cf_clearance={bool(self.cf_clearance)} | "
            f"has_cfbm={bool(self.cfbm_cookie)}"
        )

        last_exception = None

        # Используем уменьшенный таймаут для /positions (15 секунд вместо 30)
        positions_timeout = HTTP_TIMEOUT_SETTINGS.get('positions_timeout', 15)

        for attempt in range(max_retries):
            try:
                status, data = await self._request(
                    method="GET",
                    endpoint="/positions",
                    timeout=positions_timeout
                )

                if status != 200:
                    raise Exception(f"Failed to get positions: {data}")

                positions = data if isinstance(data, list) else data.get("positions", [])
                self.logger.debug(f"✓ Got {len(positions)} positions")
                return positions
                
            except Exception as e:
                last_exception = e
                is_last_attempt = (attempt == max_retries - 1)
                
                # Определяем тип ошибки
                error_str = str(e).lower()
                is_timeout = 'timeout' in error_str or 'timed out' in error_str
                is_network = 'curl' in error_str or 'connection' in error_str
                is_cf_challenge = 'cloudflare' in error_str or '403' in error_str or '503' in error_str
                
                if is_last_attempt:
                    # Последняя попытка - прокидываем ошибку выше
                    self.logger.error(
                        f"Failed to get positions after {max_retries} attempts | "
                        f"last_error={e}"
                    )
                    raise
                else:
                    # Повторяем при таймаутах и сетевых ошибках
                    if is_timeout or is_network or is_cf_challenge:
                        delay = base_delay * (2 ** attempt)  # Exponential backoff
                        self.logger.debug(
                            f"Retry {attempt + 1}/{max_retries} getting positions | "
                            f"error={e} | retrying in {delay}s"
                        )
                        await asyncio.sleep(delay)
                    else:
                        # Другие ошибки (auth errors) - не ретраим
                        raise
        
        # Не должны сюда попасть, но на всякий случай
        if last_exception:
            raise last_exception
        return []

    @staticmethod
    def _safe_float(value: Any) -> float:
        """Аккуратно преобразовать значение к float."""
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    def _normalize_portfolio_balance(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Привести ответ /portfolio к форме, совместимой с /account/balance."""
        balance = self._safe_float(data.get("balance"))
        upnl = self._safe_float(data.get("upnl"))

        return {
            "available": balance,
            "balance": balance,
            "total": balance,
            "equity": balance + upnl,
            "upnl": upnl,
            "source": "portfolio",
            "raw": data
        }

    async def _fetch_public_metadata_stats(self) -> Dict[str, Any]:
        """Получить публичную metadata/stats напрямую."""
        session = await self._get_session()
        response = await session.get(
            f"{PRICE_API_URL}/metadata/stats",
            headers={
                "Accept": "application/json",
                "User-Agent": self._get_user_agent(),
                "Origin": "https://omni.variational.io",
                "Referer": "https://omni.variational.io/"
            },
            timeout=HTTP_TIMEOUT_SETTINGS['total_timeout']
        )

        if response.status_code != 200:
            raise Exception(
                f"Failed to get metadata stats: status={response.status_code}, body={response.text[:300]}"
            )

        try:
            data = response.json()
        except Exception:
            data = json.loads(response.text)

        if not isinstance(data, dict):
            raise Exception("Metadata stats response is not a JSON object")

        return data

    # =========================================================================
    # Trading - Quotes
    # =========================================================================

    def _build_instrument(
        self,
        underlying: str,
        instrument_type: str = "perpetual_future",
        settlement_asset: str = "USDC",
        funding_interval_s: int = 3600
    ) -> Dict[str, Any]:
        """Сформировать объект инструмента для API"""
        return {
            "underlying": underlying.upper(),
            "instrument_type": instrument_type,
            "settlement_asset": settlement_asset,
            "funding_interval_s": funding_interval_s
        }

    async def get_indicative_quote(
        self,
        underlying: str,
        qty: float
    ) -> Dict[str, Any]:
        """
        Получить индикативную котировку (RFQ).

        Args:
            underlying: Базовый актив (например, "WLD", "BTC")
            qty: Количество в базовом активе

        Returns:
            Dict с quote_id, bid, ask, mark_price и т.д.
        """
        status, data = await self._request(
            method="POST",
            endpoint="/quotes/indicative",
            json_data={
                "instrument": self._build_instrument(underlying),
                "qty": str(qty)
            }
        )

        if status != 200:
            raise Exception(f"Failed to get quote: {data}")
        
        # API иногда возвращает list вместо dict
        if isinstance(data, list):
            if len(data) > 0:
                data = data[0]
            else:
                raise Exception("Empty list response from get_indicative_quote")

        return data

    async def accept_quote(
        self,
        quote_id: str,
        side: str,
        max_slippage: float = 0.05,
        is_reduce_only: bool = False
    ) -> Dict[str, Any]:
        """
        Принять котировку (исполнить ордер).

        Args:
            quote_id: ID котировки из get_indicative_quote
            side: "buy" или "sell"
            max_slippage: Максимальное проскальзывание (0.05 = 5%)
            is_reduce_only: True для закрытия позиции

        Returns:
            Dict с rfq_id
        """
        status, data = await self._request(
            method="POST",
            endpoint="/quotes/accept",
            json_data={
                "quote_id": quote_id,
                "side": side.lower(),
                "max_slippage": max_slippage,
                "is_reduce_only": is_reduce_only
            }
        )

        if status != 200:
            raise Exception(f"Failed to accept quote: {data}")

        # API может вернуть list вместо dict в случае ошибки
        if isinstance(data, list):
            if len(data) > 0:
                data = data[0]  # Берем первый элемент
            else:
                raise Exception("Empty response from accept_quote")

        self.logger.info(
            f"Quote accepted | quote_id={quote_id[:8]}... | "
            f"side={side} | reduce_only={is_reduce_only}"
        )

        return data

    # =========================================================================
    # Trading - Limit Orders
    # =========================================================================

    async def place_limit_order(
        self,
        underlying: str,
        side: str,
        qty: float,
        limit_price: float,
        is_reduce_only: bool = False,
        account_name: str = None
    ) -> Dict[str, Any]:
        """
        Разместить лимитный ордер.

        Args:
            underlying: Базовый актив
            side: "buy" или "sell"
            qty: Количество
            limit_price: Лимитная цена
            is_reduce_only: True для закрытия позиции
            account_name: Имя аккаунта для логирования

        Returns:
            Dict с order_id
        """
        status, data = await self._request(
            method="POST",
            endpoint="/orders/new/limit",
            json_data={
                "order_type": "limit",
                "instrument": self._build_instrument(underlying),
                "side": side.lower(),
                "qty": str(qty),
                "limit_price": str(limit_price),
                "is_reduce_only": is_reduce_only
            }
        )

        if status != 200:
            raise Exception(f"Failed to place limit order: {data}")

        account_info = f"{account_name or self.eth_address[:8]} | "
        self.logger.info(
            f"Limit order placed | {account_info}"
            f"market={underlying} | side={side} | qty={qty} | price={limit_price} | reduce_only={is_reduce_only}"
        )

        return data

    async def place_stop_loss_order(
        self,
        underlying: str,
        side: str,
        qty: float,
        trigger_price: float,
        is_reduce_only: bool = True,
        is_auto_resize: bool = True,
        use_mark_price: bool = True,
        account_name: str = None
    ) -> Dict[str, Any]:
        """
        Разместить стоп-лосс ордер через /orders/new/limit с order_type=stop_loss.

        Variational использует endpoint /orders/new/limit, но с order_type="stop_loss"
        и trigger_price вместо limit_price. Ордер срабатывает когда mark price
        достигает trigger_price.

        Args:
            underlying: Базовый актив (BTC, ETH, WLD и т.д.)
            side: "buy" (закрытие short) или "sell" (закрытие long)
            qty: Количество в базовом активе
            trigger_price: Цена триггера стоп-лосса
            is_reduce_only: True для закрытия существующей позиции
            is_auto_resize: Автоматическое изменение размера при частичном закрытии
            use_mark_price: Использовать mark price для триггера
            account_name: Имя аккаунта для логирования

        Returns:
            Dict с rfq_id и т.д.
        """
        status, data = await self._request(
            method="POST",
            endpoint="/orders/new/limit",
            json_data={
                "order_type": "stop_loss",
                "side": side.lower(),
                "instrument": self._build_instrument(underlying),
                "qty": str(qty),
                "trigger_price": str(trigger_price),
                "is_auto_resize": is_auto_resize,
                "use_mark_price": use_mark_price,
                "is_reduce_only": is_reduce_only
            }
        )

        if status != 200:
            raise Exception(f"Failed to place stop-loss order: {data}")

        account_info = f"{account_name or self.eth_address[:8]} | "
        self.logger.info(
            f"Stop-loss order placed | {account_info}"
            f"market={underlying} | side={side} | qty={qty} | "
            f"trigger={trigger_price} | reduce_only={is_reduce_only}"
        )

        return data

    async def get_tpsl_orders(
        self,
        underlying: str,
        side: str
    ) -> List[Dict[str, Any]]:
        """
        Получить TP/SL ордера для инструмента.

        Args:
            underlying: Базовый актив
            side: "buy" или "sell"

        Returns:
            Список TP/SL ордеров
        """
        status, data = await self._request(
            method="POST",
            endpoint="/orders/tpsl",
            json_data={
                "instrument": self._build_instrument(underlying),
                "side": side.lower()
            }
        )

        if status != 200:
            raise Exception(f"Failed to get TP/SL orders: {data}")

        return data if isinstance(data, list) else []

    async def cancel_order(self, rfq_id: str) -> bool:
        """Отменить ордер по RFQ ID
        
        Args:
            rfq_id: RFQ ID ордера (не order_id!)
            
        Returns:
            True если ордер успешно отменён
        """
        status, data = await self._request(
            method="POST",
            endpoint="/orders/cancel",
            json_data={"rfq_id": rfq_id}
        )

        if status != 200:
            self.logger.warning(f"Failed to cancel order | rfq_id={rfq_id} | response={data}")
            return False

        self.logger.info(f"Order cancelled | rfq_id={rfq_id}")
        return True

    async def cancel_all_orders(self) -> bool:
        """Отменить все pending ордера
        
        Получает список pending ордеров и отменяет каждый по rfq_id.
        
        Returns:
            True если все ордера успешно отменены или ордеров нет
        """
        try:
            # Получаем список pending ордеров
            orders = await self.get_pending_orders()
            
            if not orders:
                self.logger.debug("No pending orders to cancel")
                return True
            
            self.logger.info(f"Cancelling {len(orders)} pending orders...")
            
            cancelled = 0
            failed = 0
            
            for order in orders:
                rfq_id = order.get("rfq_id")
                if not rfq_id:
                    self.logger.warning(f"Order without rfq_id: {order}")
                    failed += 1
                    continue
                    
                if await self.cancel_order(rfq_id):
                    cancelled += 1
                else:
                    failed += 1
            
            if failed > 0:
                self.logger.warning(f"Cancelled {cancelled} orders, failed to cancel {failed}")
                return False
            
            self.logger.info(f"All {cancelled} orders cancelled")
            return True
            
        except Exception as e:
            self.logger.error(f"Failed to cancel all orders: {e}")
            return False

    def _normalize_orders_response(self, data: Any) -> List[Dict[str, Any]]:
        """Привести ответ /orders/v2 к единому списку ордеров."""
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            result = data.get("result")
            if isinstance(result, list):
                return result
            orders = data.get("orders")
            if isinstance(orders, list):
                return orders
        return []

    async def get_orders(self) -> List[Dict[str, Any]]:
        """
        Получить список последних ордеров.

        Актуальный `/orders/v2` больше не принимает query-параметр `status`
        в формате, который использовал старый код, поэтому забираем список
        целиком и фильтруем локально.
        """
        status, data = await self._request(
            method="GET",
            endpoint="/orders/v2"
        )

        if status != 200:
            raise Exception(f"Failed to get orders: {data}")

        return self._normalize_orders_response(data)

    async def get_order_by_rfq_id(self, rfq_id: str) -> Optional[Dict[str, Any]]:
        """Найти ордер по RFQ ID в последних ордерах."""
        orders = await self.get_orders()
        for order in orders:
            if order.get("rfq_id") == rfq_id:
                return order
        return None

    async def get_pending_orders(self) -> List[Dict[str, Any]]:
        """Получить активные ордера"""
        orders = await self.get_orders()
        return [
            order for order in orders
            if str(order.get("status", "")).lower() == "pending"
        ]

    # =========================================================================
    # Deposit (EIP-712 Permit)
    # =========================================================================

    async def get_usdc_allowance(self) -> int:
        """Получить текущий allowance USDC для settlement pool"""
        status, data = await self._request(
            method="GET",
            endpoint=f"/token/allowance/{self.eth_address}"
        )

        if status != 200:
            self.logger.warning(f"Failed to get allowance: {data}")
            return 0

        return int(data.get("allowance", 0))

    async def get_permit_nonce(self) -> int:
        """Получить nonce для EIP-712 permit"""
        status, data = await self._request(
            method="GET",
            endpoint=f"/token/nonce/{self.eth_address}"
        )

        if status != 200:
            raise Exception(f"Failed to get permit nonce: {data}")

        return int(data.get("nonce", 0))

    def sign_permit(
        self,
        amount: int,
        nonce: int,
        deadline: int
    ) -> Tuple[int, bytes, bytes]:
        """
        Подписать EIP-712 Permit сообщение для gasless approve.

        Args:
            amount: Сумма в wei (6 decimals для USDC)
            nonce: Текущий nonce
            deadline: Unix timestamp дедлайна

        Returns:
            Tuple[v, r, s] компоненты подписи
        """
        # EIP-712 typed data
        typed_data = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"}
                ],
                "Permit": [
                    {"name": "owner", "type": "address"},
                    {"name": "spender", "type": "address"},
                    {"name": "value", "type": "uint256"},
                    {"name": "nonce", "type": "uint256"},
                    {"name": "deadline", "type": "uint256"}
                ]
            },
            "primaryType": "Permit",
            "domain": {
                "name": USDC_PERMIT_DOMAIN['name'],
                "version": USDC_PERMIT_DOMAIN['version'],
                "chainId": CHAIN_ID,
                "verifyingContract": USDC_CONTRACT
            },
            "message": {
                "owner": self.eth_address,
                "spender": SETTLEMENT_POOL_CONTRACT,
                "value": amount,
                "nonce": nonce,
                "deadline": deadline
            }
        }

        # Подписываем
        signed = self.account.sign_typed_data(
            typed_data["domain"],
            typed_data["types"],
            typed_data["message"]
        )

        v = signed.v
        r = signed.r.to_bytes(32, 'big')
        s = signed.s.to_bytes(32, 'big')

        return v, r, s

    async def deposit_with_permit(self, amount_usdc: float) -> bool:
        """
        Депозит USDC с использованием gasless permit.

        Args:
            amount_usdc: Сумма в USDC

        Returns:
            True если успешно
        """
        try:
            # Конвертируем в wei (6 decimals)
            amount_wei = int(amount_usdc * 10**6)

            # Получаем nonce
            nonce = await self.get_permit_nonce()

            # Deadline через 1 час
            deadline = int((datetime.now() + timedelta(hours=1)).timestamp())

            # Подписываем permit
            v, r, s = self.sign_permit(amount_wei, nonce, deadline)

            # Формируем данные запроса
            request_data = {
                "amount": str(amount_wei),
                "deadline": deadline,
                "v": v,
                "r": "0x" + r.hex(),
                "s": "0x" + s.hex()
            }

            # Отправляем permit + deposit
            status, data = await self._request(
                method="POST",
                endpoint="/account/deposit_with_permit",
                json_data=request_data
            )

            if status != 200:
                raise Exception(f"Deposit failed: {data}")

            self.logger.success(
                f"Deposit successful | amount=${amount_usdc} | address={self.eth_address[:10]}..."
            )
            return True

        except Exception as e:
            self.logger.error(
                f"Deposit failed | amount=${amount_usdc} | "
                f"address={self.eth_address[:10]}... | error={e}"
            )
            return False

    # =========================================================================
    # Market Data
    # =========================================================================

    async def get_markets(self) -> List[Dict[str, Any]]:
        """Получить список доступных рынков"""
        try:
            status, data = await self._request(
                method="GET",
                endpoint="/markets",
                auth_required=False
            )

            if status == 200:
                return data if isinstance(data, list) else data.get("markets", [])

            self.logger.warning(f"/markets returned status={status}, trying metadata/stats fallback")
        except Exception as e:
            self.logger.warning(f"/markets endpoint unavailable, trying metadata/stats fallback | error={e}")

        data = await self._fetch_public_metadata_stats()
        listings = data.get("listings", [])
        markets = []

        for listing in listings:
            ticker = (listing.get("ticker") or "").upper()
            if not ticker:
                continue

            markets.append({
                "ticker": ticker,
                "underlying": ticker,
                "name": listing.get("name") or ticker,
                "instrument_type": "perpetual_future",
                "settlement_asset": "USDC",
                "funding_interval_s": listing.get("funding_interval_s", 3600),
                "mark_price": listing.get("mark_price"),
                "funding_rate": listing.get("funding_rate"),
                "volume_24h": listing.get("volume_24h"),
                "open_interest": listing.get("open_interest"),
                "base_spread_bps": listing.get("base_spread_bps"),
                "quotes": listing.get("quotes", {}),
                "raw": listing
            })

        return markets

    async def get_mark_price(self, underlying: str) -> float:
        """Получить mark price для инструмента"""
        quote = await self.get_indicative_quote(underlying, 1)
        return float(quote.get("mark_price", 0))

    async def get_candles(
        self,
        underlying: str,
        interval: str = "1h",
        limit: int = 100
    ) -> List[Dict[str, Any]]:
        """
        Получить исторические свечи.

        Args:
            underlying: Базовый актив
            interval: Интервал (1m, 5m, 15m, 1h, 4h, 1d)
            limit: Количество свечей

        Returns:
            Список свечей
        """
        now = datetime.utcnow()
        interval_map = {
            "1m": timedelta(minutes=1),
            "5m": timedelta(minutes=5),
            "15m": timedelta(minutes=15),
            "1h": timedelta(hours=1),
            "4h": timedelta(hours=4),
            "1d": timedelta(days=1),
        }
        candle_delta = interval_map.get(interval, timedelta(hours=1))
        start_dt = now - candle_delta * max(limit, 1)
        iso_start = start_dt.replace(microsecond=0).isoformat() + "Z"
        iso_end = now.replace(microsecond=0).isoformat() + "Z"
        iso_ms_start = start_dt.isoformat(timespec='milliseconds') + "Z"
        iso_ms_end = now.isoformat(timespec='milliseconds') + "Z"

        request_variants = [
            {
                "underlying": underlying.upper(),
                "period": interval,
                "start": iso_start,
                "end": iso_end,
                "limit": limit
            },
            {
                "underlying": underlying.upper(),
                "period": interval,
                "start": iso_ms_start,
                "end": iso_ms_end,
                "limit": limit
            },
            {
                "underlying": underlying.upper(),
                "period": interval,
                "start": int(start_dt.timestamp()),
                "end": int(now.timestamp()),
                "limit": limit
            },
            {
                "underlying": underlying.upper(),
                "period": interval,
                "start": int(start_dt.timestamp() * 1000),
                "end": int(now.timestamp() * 1000),
                "limit": limit
            },
            {
                "underlying": underlying.upper(),
                "interval": interval,
                "limit": limit
            }
        ]

        last_error = None
        collected_errors = []

        for params in request_variants:
            try:
                status, data = await self._request(
                    method="GET",
                    endpoint="/candles",
                    params=params,
                    auth_required=False
                )

                if status == 200:
                    return data if isinstance(data, list) else data.get("candles", [])

                last_error = Exception(f"status={status}, response={data}")
                collected_errors.append(str(last_error))
            except Exception as e:
                last_error = e
                collected_errors.append(str(e))
                if "cloudflare challenge" in str(e).lower():
                    break

        unique_errors = []
        for error in collected_errors:
            if error not in unique_errors:
                unique_errors.append(error)

        raise Exception(
            "Failed to get candles: endpoint contract appears to have changed. "
            f"Observed errors: {' | '.join(unique_errors[:4])}"
        )

    # =========================================================================
    # Referral
    # =========================================================================

    async def validate_referral_code(self, referral_code: str) -> bool:
        """
        Проверить валидность реферального кода (GET запрос как в браузере).
        
        Этот запрос делается ДО регистрации аккаунта!
        """
        status, data = await self._request(
            method="GET",
            endpoint=f"/auth/referrals/validate?address={self.eth_address}&code={referral_code}",
            auth_required=False
        )

        if status == 200:
            self.logger.debug(f"Referral code validated | code={referral_code} | response={data}")
            return True
        else:
            self.logger.warning(f"Referral code validation failed | code={referral_code} | response={data}")
            return False

    async def apply_referral_code(self, referral_code: str) -> bool:
        """Применить реферальный код к аккаунту"""
        status, data = await self._request(
            method="POST",
            endpoint="/referral/apply",
            json_data={"referral_code": referral_code}
        )

        if status != 200:
            self.logger.warning(f"Failed to apply referral code: {data}")
            return False

        self.logger.info(f"Referral code applied | code={referral_code}")
        return True

    # =========================================================================
    # Utility
    # =========================================================================

    def get_credentials(self) -> Dict[str, Any]:
        """Получить credentials для сохранения в БД"""
        return {
            "eth_address": self.eth_address,
            "jwt_token": self.jwt_token,
            "jwt_expires_at": (
                self.jwt_expires_at.isoformat()
                if self.jwt_expires_at else None
            ),
            "session_id": self.session_id,
            "cf_clearance": self.cf_clearance,
            "cf_clearance_expires_at": (
                self.cf_clearance_expires_at.isoformat()
                if self.cf_clearance_expires_at else None
            ),
            "cfbm_cookie": self.cfbm_cookie,
            "cfbm_expires_at": (
                self.cfbm_expires_at.isoformat()
                if self.cfbm_expires_at else None
            ),
            "cfuvid_cookie": self.cfuvid_cookie,
            "cf_user_agent": self.cf_user_agent
        }

    @classmethod
    def from_db_account(cls, account: Dict[str, Any], logger=None) -> 'VariationalClient':
        """
        Создать клиент из записи БД.

        Args:
            account: Dict из DatabaseManager.get_account()
            logger: Логгер

        Returns:
            Инстанс VariationalClient с восстановленными credentials
        """
        jwt_expires = None
        if account.get("jwt_expires_at"):
            try:
                jwt_expires = datetime.fromisoformat(account["jwt_expires_at"])
            except:
                pass

        return cls(
            eth_private_key=account["eth_private_key"],
            proxy=account.get("proxy"),
            logger=logger,
            jwt_token=account.get("jwt_token"),
            jwt_expires_at=jwt_expires,
            cf_clearance=account.get("cf_clearance"),
            cfbm_cookie=account.get("cfbm_cookie"),
            cfuvid_cookie=account.get("cfuvid_cookie"),
            cf_user_agent=account.get("cf_user_agent")  # ← FIX: Передаем User-Agent из БД!
        )
