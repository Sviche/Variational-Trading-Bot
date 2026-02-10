"""
Variational Bot - Internal Constants
Технические настройки для Variational Protocol (Arbitrum)
"""

from pathlib import Path

# === Пути к файлам ===
USER_DATA_DIR = Path("user_data")
PRIVATE_KEYS_FILE = USER_DATA_DIR / "private_keys.txt"
PROXIES_FILE = USER_DATA_DIR / "proxies.txt"
DATABASE_FILE = Path("database") / "variational_bot.db"

# Paths dict для совместимости
PATHS = {
    'user_data': str(USER_DATA_DIR),
    'private_keys': str(PRIVATE_KEYS_FILE),
    'proxies': str(PROXIES_FILE),
    'database': str(DATABASE_FILE),
}

# === Variational API URLs ===
BASE_URL = "https://omni.variational.io/api"
WS_URL = "wss://omni-ws-server.prod.ap-northeast-1.variational.io"  # Deprecated, use PRICE_API_URL

# REST API для цен (публичный, без аутентификации)
PRICE_API_URL = "https://omni-client-api.prod.ap-northeast-1.variational.io"
PRICE_CACHE_TTL = 5.0  # Время жизни кэша цен (сек)

# Arbitrum Chain ID
CHAIN_ID = 42161

# USDC контракт на Arbitrum
USDC_CONTRACT = "0xaf88d065e77c8cc2239327c5edb3a432268e5831"

# Variational Settlement Pool контракт
SETTLEMENT_POOL_CONTRACT = "0xce94caf3d9ef916d2e4a83913fd899b1cd152fa2"

# === Instrument Format ===
# Variational использует объект instrument вместо строки market
DEFAULT_FUNDING_INTERVAL = 3600  # 1 hour
DEFAULT_SETTLEMENT_ASSET = "USDC"
DEFAULT_INSTRUMENT_TYPE = "perpetual_future"

# === Настройки Retry ===
RETRY_SETTINGS = {
    'max_retries': 3,
    'base_delay': 1.0,  # Базовая задержка (exponential backoff)
}

# === Настройки HTTP таймаутов ===
# При работе через прокси нужны увеличенные таймауты
HTTP_TIMEOUT_SETTINGS = {
    'connect_timeout': 15,    # Таймаут на установку соединения (сек)
    'total_timeout': 30,      # Общий таймаут запроса (сек) - уменьшено с 60 до 30
    'read_timeout': 45,       # Таймаут на чтение данных (сек)
    'positions_timeout': 25,  # Таймаут для /positions endpoint (увеличено для медленных прокси)
}

# === Price API настройки (REST вместо WebSocket) ===
# Всегда используем REST API для получения цен (WebSocket deprecated)
USE_PRICE_API = True

PRICE_API_CONFIG = {
    'enabled': True,                # Использовать REST API для получения цен
    'cache_ttl': 5.0,               # Время жизни кэша (сек)
    'update_interval': 5.0,         # Интервал автообновления (сек)
    'request_timeout': 10.0,        # Таймаут запроса (сек)
}

# === WebSocket настройки (deprecated, используется REST API) ===
WEBSOCKET_CONFIG = {
    'enabled': False,               # Отключено, используем REST API
    'cache_max_age': 2.0,           # Макс возраст данных в кеше (сек)
    'fallback_to_rest': True,       # Fallback на REST API если WebSocket недоступен
    'check_interval': 3,            # Проверять статус каждые 3 сек
    'reconnect_delay': 5.0,         # Задержка перед переподключением (сек)
}

# === Cloudflare / Captcha настройки ===
CLOUDFLARE_CONFIG = {
    'cookie_refresh_interval': 1800,  # Обновлять cookies каждые 30 минут
    'cf_clearance_lifetime': 1800,    # Время жизни cf_clearance (~30 мин)
    'cfbm_lifetime': 1800,            # Время жизни __cf_bm (~30 мин)
    'turnstile_sitekey': '0x4AAAAAAA2uzUXt_KvBDwd3',  # Cloudflare Turnstile sitekey
    'page_url': 'https://omni.variational.io',        # URL страницы для captcha
}

# === JWT настройки ===
JWT_CONFIG = {
    'lifetime_days': 7,               # Время жизни JWT токена
    'refresh_before_expiry_hours': 24,  # Обновлять за N часов до истечения
}

# === Настройки Onboarding ===
ONBOARDING_CONFIG = {
    'auto_onboard_enabled': True,        # Автоматический onboarding при запуске
    'delay_between_accounts': 10.0,      # Задержка между регистрацией аккаунтов (сек)
}

# === Лимитные ордера (обратная совместимость) ===
LIMIT_ORDER_CONFIG = {
    'websocket_enabled': WEBSOCKET_CONFIG['enabled'],
    'websocket_cache_max_age': WEBSOCKET_CONFIG['cache_max_age'],
    'websocket_fallback_to_rest': WEBSOCKET_CONFIG['fallback_to_rest'],
    'check_interval': WEBSOCKET_CONFIG['check_interval'],
    'use_market_fallback': True,  # Использовать market order если лимитка не исполнилась
}

# === Оркестратор (обратная совместимость) ===
ORCHESTRATOR_CONFIG = {
    'use_balanced_pool': True,  # Всегда используем балансировку
}

# === EIP-712 Domain для USDC Permit ===
USDC_PERMIT_DOMAIN = {
    'name': 'USD Coin',
    'version': '2',
    'chainId': hex(CHAIN_ID),
    'verifyingContract': USDC_CONTRACT,
}

# === Captcha Service Auto-Detection ===
# Определяется автоматически по формату ключа:
# - Solvium: ключи содержат только UPPERCASE буквы и цифры (новый приоритетный сервис)
# - Capsolver: 32 символа hex (a-f0-9) с префиксом CAP-/CAI-
# - 2captcha: 32 символа alphanumeric
# - AntiCaptcha: UUID формат
CAPTCHA_SERVICES = {
    'solvium': {
        'base_url': 'https://captcha.solvium.io/api/v1',
        'task_url': 'https://captcha.solvium.io/api/v1/task',
        'status_url': 'https://captcha.solvium.io/api/v1/task/status',
        'cloudflare_interstitial': 'cloudflare-interstitial',  # Для Cloudflare JS Challenge
        'turnstile': 'turnstile',  # Для Turnstile капчи
    },
    'capsolver': {
        'base_url': 'https://api.capsolver.com',
        'turnstile_task_type': 'AntiTurnstileTaskProxyLess',
    },
    '2captcha': {
        'base_url': 'https://2captcha.com',
        'in_url': 'https://2captcha.com/in.php',
        'res_url': 'https://2captcha.com/res.php',
        'turnstile_task_type': 'turnstile',
    },
    'anti-captcha': {
        'base_url': 'https://api.anti-captcha.com',
        'turnstile_task_type': 'TurnstileTaskProxyless',
    },
}
