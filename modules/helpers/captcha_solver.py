"""
Captcha Solver - Решение Cloudflare капчи для Variational

Поддерживаемые сервисы:
- Solvium (solvium.io) - рекомендуется для Cloudflare Bot Management
- Capsolver (capsolver.com)
- 2Captcha (2captcha.com)
- AntiCaptcha (anti-captcha.com)

Автоопределение сервиса по формату ключа.
"""

import asyncio
from curl_cffi.requests import AsyncSession
from typing import Optional, Dict, Any, Literal
from enum import Enum

from modules.core.logger import setup_logger
from modules.core.constants import (
    CLOUDFLARE_CONFIG,
    CAPTCHA_SERVICES
)


class CaptchaService(Enum):
    """Поддерживаемые сервисы решения капчи"""
    SOLVIUM = "solvium"  # Приоритетный для Cloudflare Bot Management
    CAPSOLVER = "capsolver"
    TWO_CAPTCHA = "2captcha"
    ANTI_CAPTCHA = "anti-captcha"


class CaptchaSolver:
    """
    Универсальный решатель Cloudflare Turnstile капчи.

    Автоматически определяет сервис по формату API ключа:
    - Capsolver: 32 символа hex
    - 2Captcha: 32 символа hex (начинается с длинного ключа)
    - AntiCaptcha: 32 символа

    Usage:
        solver = CaptchaSolver(api_key="your_key")
        token = await solver.solve_turnstile(page_url, proxy)
    """

    def __init__(
        self,
        api_key: str,
        logger=None,
        service: Optional[CaptchaService] = None,
        timeout: int = 180,
        max_retries: int = 3
    ):
        """
        Инициализация решателя капчи.

        Args:
            api_key: API ключ сервиса капчи
            logger: Логгер
            service: Явное указание сервиса (если None - автоопределение)
            timeout: Таймаут ожидания решения (секунды)
            max_retries: Макс. кол-во попыток
        """
        self.api_key = api_key
        self.logger = logger or setup_logger()
        self.timeout = timeout
        self.max_retries = max_retries
        self.sitekey = CLOUDFLARE_CONFIG['turnstile_sitekey']
        self.page_url = CLOUDFLARE_CONFIG['page_url']

        # Автоопределение сервиса если не указан явно
        if service is None:
            self.service = self._detect_service(api_key)
        else:
            self.service = service

        self.logger.debug(f"Captcha solver инициализирован: {self.service.value}")

    def _detect_service(self, api_key: str) -> CaptchaService:
        """
        Автоопределение сервиса по формату API ключа.

        Логика:
        - Solvium: ключи содержат только UPPERCASE буквы и цифры (длина ~32)
        - Capsolver: ключи имеют формат CAP-XXXXX... или CAI-XXXXX...
        - 2Captcha/AntiCaptcha: 32 символа hex без префикса
        - Если есть буквы a-f и цифры (32 символа) - скорее всего 2captcha

        В реальности все три сервиса используют похожие форматы,
        поэтому по умолчанию пробуем Solvium (лучше для Cloudflare Bot Management)
        """
        original_key = api_key.strip()
        api_key = original_key.upper()

        # Capsolver использует ключи с префиксом CAP- или CAI-
        if api_key.startswith('CAP-') or api_key.startswith('CAI-'):
            return CaptchaService.CAPSOLVER

        # Solvium: ключи содержат только UPPERCASE буквы (A-Z) и цифры, без спец. символов
        # Типичный формат: MSKLTVDJGHFIEA0UUVYL3YMALO1AUPXY (32 символа)
        if len(original_key) >= 20 and all(c.isalnum() for c in original_key):
            # Проверяем что есть хотя бы буквы (не чисто hex)
            has_letters_beyond_hex = any(c.upper() not in '0123456789ABCDEF' for c in original_key)
            if has_letters_beyond_hex:
                return CaptchaService.SOLVIUM

        # Проверяем длину ключа
        key_length = len(api_key)

        # AntiCaptcha использует ключи длиной 32 символа
        # 2Captcha тоже ~32 символа
        # Capsolver может быть разной длины

        if key_length == 32:
            # Пробуем определить по символам
            # 2captcha обычно только hex (0-9, a-f)
            if all(c in '0123456789abcdef' for c in original_key.lower()):
                # Это может быть 2captcha или anti-captcha
                # По умолчанию используем 2captcha как более популярный
                return CaptchaService.TWO_CAPTCHA
            else:
                # Есть другие символы - скорее всего AntiCaptcha
                return CaptchaService.ANTI_CAPTCHA

        # По умолчанию пробуем Solvium (лучше для Cloudflare)
        return CaptchaService.SOLVIUM

    async def solve_turnstile(
        self,
        page_url: Optional[str] = None,
        proxy: Optional[str] = None
    ) -> Optional[Dict[str, str]]:
        """
        Решить Cloudflare challenge и получить cf_clearance cookie + userAgent.

        Args:
            page_url: URL страницы с капчей (по умолчанию из config)
            proxy: Прокси в формате http://user:pass@ip:port

        Returns:
            Dict с ключами 'cf_clearance' и 'user_agent', или None при ошибке
        """
        url = page_url or self.page_url

        for attempt in range(1, self.max_retries + 1):
            try:
                self.logger.debug(
                    f"Solving Cloudflare challenge | attempt={attempt}/{self.max_retries}"
                )

                if self.service == CaptchaService.SOLVIUM:
                    # Solvium - лучший для Cloudflare Bot Management
                    result = await self._solve_cloudflare_solvium(url, proxy)
                elif self.service == CaptchaService.CAPSOLVER:
                    # Capsolver для получения cf_clearance через AntiCloudflareTask
                    result = await self._solve_cloudflare_capsolver(url, proxy)
                elif self.service == CaptchaService.TWO_CAPTCHA:
                    result = await self._solve_cloudflare_2captcha(url, proxy)
                elif self.service == CaptchaService.ANTI_CAPTCHA:
                    result = await self._solve_cloudflare_anticaptcha(url, proxy)
                else:
                    raise ValueError(f"Unknown captcha service: {self.service}")

                if result:
                    self.logger.success(f"Turnstile captcha solved successfully")
                    return result

            except Exception as e:
                self.logger.warning(
                    f"Captcha solving failed | attempt={attempt} | error={e}"
                )
                if attempt < self.max_retries:
                    await asyncio.sleep(5)

        self.logger.error(f"Failed to solve captcha after {self.max_retries} attempts")
        return None

    async def _solve_cloudflare_capsolver(
        self,
        page_url: str,
        proxy: Optional[str] = None
    ) -> Optional[Dict[str, str]]:
        """
        Решение Cloudflare challenge через Capsolver AntiCloudflareTask.
        Возвращает dict с cf_clearance и user_agent.
        
        ВАЖНО: AntiCloudflareTask ТРЕБУЕТ прокси! Без прокси cf_clearance 
        будет привязан к IP Capsolver и не будет работать с вашим IP.
        """
        config = CAPTCHA_SERVICES['capsolver']
        create_url = f"{config['base_url']}/createTask"
        result_url = f"{config['base_url']}/getTaskResult"

        # Конвертируем прокси в формат Capsolver: ip:port:user:pass
        capsolver_proxy = self._convert_proxy_to_capsolver_format(proxy)
        
        # AntiCloudflareTask требует прокси
        if not capsolver_proxy:
            self.logger.warning(
                "⚠️  AntiCloudflareTask WITHOUT proxy! cf_clearance will be bound to Capsolver's IP"
            )
        else:
            # Логируем хост прокси для отладки (без credentials)
            proxy_host = capsolver_proxy.split(':')[0] if capsolver_proxy else 'none'
            self.logger.info(f"✓ Using proxy for Capsolver: {proxy_host}:*** (cf_clearance will be bound to THIS IP)")
        
        # Используем AntiCloudflareTask для получения cf_clearance
        task = {
            "type": "AntiCloudflareTask",
            "websiteURL": page_url,
        }
        
        # Добавляем прокси (обязательно для AntiCloudflareTask)
        if capsolver_proxy:
            task["proxy"] = capsolver_proxy
            self.logger.debug(f"Capsolver task with proxy: {capsolver_proxy.split(':')[0]}:***")

        async with AsyncSession(impersonate="chrome131", verify=False, timeout=60) as session:
            # Создаем задачу
            resp = await session.post(create_url, json={
                "clientKey": self.api_key,
                "task": task
            })
            data = resp.json()

            if data.get("errorId", 0) != 0:
                error_desc = data.get('errorDescription', 'Unknown error')
                
                # Специальная обработка ошибки подключения к прокси
                if 'proxy' in error_desc.lower() and ('connect' in error_desc.lower() or 'failed' in error_desc.lower()):
                    self.logger.error(
                        f"Capsolver proxy connection failed. "
                        f"Your proxy provider likely requires IP whitelist. "
                        f"Solution: Add Capsolver server IPs to your proxy whitelist, "
                        f"or disable IP whitelist in NodeMaven settings (use username:password auth only)."
                    )
                
                raise Exception(f"Capsolver create task error: {error_desc}")

            task_id = data.get("taskId")
            if not task_id:
                raise Exception("No taskId in Capsolver response")

            # Ждем результат
            start_time = asyncio.get_event_loop().time()
            while True:
                if asyncio.get_event_loop().time() - start_time > self.timeout:
                    raise TimeoutError("Capsolver timeout")

                await asyncio.sleep(3)

                resp = await session.post(result_url, json={
                    "clientKey": self.api_key,
                    "taskId": task_id
                })
                result = resp.json()

                if result.get("errorId", 0) != 0:
                    raise Exception(f"Capsolver error: {result.get('errorDescription')}")

                status = result.get("status")
                if status == "ready":
                    solution = result.get("solution", {})
                    self.logger.debug(f"Capsolver solution: {solution}")
                    
                    # Получаем userAgent (критически важно для Cloudflare!)
                    user_agent = solution.get("userAgent", "")
                    
                    # AntiCloudflareTask возвращает cf_clearance в cookies
                    cookies = solution.get("cookies", {})
                    self.logger.debug(f"Capsolver cookies: {cookies}")
                    
                    # Собираем ВСЕ cookies в dict (включая __cf_bm и другие)
                    all_cookies = {}
                    
                    if isinstance(cookies, list):
                        # Формат: [{"name": "cf_clearance", "value": "..."}, {"name": "__cf_bm", "value": "..."}]
                        for cookie in cookies:
                            name = cookie.get("name")
                            value = cookie.get("value")
                            if name and value:
                                all_cookies[name] = value
                                self.logger.debug(f"Cookie: {name} = {value[:20] if len(value) > 20 else value}...")
                    elif isinstance(cookies, dict) and cookies:
                        # Формат: {"cf_clearance": "...", "__cf_bm": "..."}
                        all_cookies = cookies
                    
                    cf_value = all_cookies.get("cf_clearance")
                    
                    # Turnstile token (для передачи в /auth/login)
                    turnstile_token = solution.get("token", "")
                    
                    if cf_value:
                        self.logger.info(f"Got cf_clearance: {cf_value[:20]}... | userAgent: {user_agent[:30]}...")
                        self.logger.info(f"Total cookies from Capsolver: {len(all_cookies)}")
                        return {
                            "cf_clearance": cf_value,
                            "user_agent": user_agent,
                            "cookies": all_cookies
                        }
                    
                    raise Exception("No cf_clearance in Capsolver response")
                elif status == "failed":
                    raise Exception("Capsolver task failed")

    async def _solve_cloudflare_solvium(
        self,
        page_url: str,
        proxy: Optional[str] = None
    ) -> Optional[Dict[str, str]]:
        """
        Решение Cloudflare challenge через Solvium Python SDK.
        
        Использует метод cf_clearance() для обхода Cloudflare Bot Management.
        Это эффективнее чем Capsolver для JS Challenge.
        
        Docs: https://pypi.org/project/solvium/
        
        Returns:
            Dict с cf_clearance, user_agent, cookies или None при ошибке
        """
        try:
            from solvium import Solvium
        except ImportError:
            raise Exception(
                "Solvium library not installed. Run: pip install solvium"
            )
        
        # Конвертируем прокси в формат Solvium: http://user:pass@host:port
        solvium_proxy = self._convert_proxy_to_solvium_format(proxy)
        
        if not solvium_proxy:
            self.logger.warning(
                "⚠️  Solvium без прокси - cf_clearance будет привязан к IP Solvium!"
            )
        else:
            proxy_host = solvium_proxy.split('@')[-1].split(':')[0] if '@' in solvium_proxy else solvium_proxy.split(':')[0]
            self.logger.info(
                f"✓ Solvium с прокси: {proxy_host}:*** (cf_clearance привязан к ЭТОМУ IP)"
            )
        
        # Инициализируем Solvium client
        client = Solvium(
            api_key=self.api_key,
            timeout=self.timeout,
            verbose=False  # Используем наш logger
        )
        
        self.logger.info(f"Solvium solving Cloudflare challenge...")
        self.logger.debug(f"URL: {page_url}")
        
        try:
            # Получаем HTML страницу с Cloudflare challenge
            self.logger.debug("Fetching Cloudflare challenge page...")
            async with AsyncSession(impersonate="chrome131", verify=False, timeout=30) as session:
                # Делаем запрос через прокси чтобы получить challenge
                if solvium_proxy:
                    resp = await session.get(page_url, proxy=solvium_proxy)
                else:
                    resp = await session.get(page_url)
                
                html_content = resp.text
                status_code = resp.status_code
                
                self.logger.debug(f"Response status: {status_code}, content length: {len(html_content)}")
                
                # Проверяем что это действительно Cloudflare challenge
                if "cf-mitigated" not in html_content.lower() and "challenge" not in html_content.lower():
                    self.logger.warning("⚠️  Page may not contain Cloudflare challenge")
                
                # Конвертируем HTML в base64
                import base64
                body_b64 = base64.b64encode(html_content.encode()).decode()
                self.logger.debug(f"HTML encoded to base64: {len(body_b64)} chars")
            
            # Используем метод cf_clearance для Cloudflare JS Challenge
            # Сигнатура: cf_clearance(pageurl, body_b64, proxy)
            self.logger.debug(f"Calling Solvium cf_clearance with proxy={solvium_proxy[:30] if solvium_proxy else 'none'}...")
            
            try:
                if solvium_proxy:
                    solution = await client.cf_clearance(
                        pageurl=page_url,
                        body_b64=body_b64,
                        proxy=solvium_proxy
                    )
                else:
                    # Без прокси может не работать - Solvium требует прокси
                    self.logger.warning("⚠️  cf_clearance without proxy - may fail!")
                    solution = await client.cf_clearance(
                        pageurl=page_url,
                        body_b64=body_b64,
                        proxy=""
                    )
            except Exception as solvium_error:
                self.logger.error(f"Solvium library error: {solvium_error}")
                self.logger.error(f"Error type: {type(solvium_error).__name__}")
                import traceback
                self.logger.error(f"Traceback: {traceback.format_exc()}")
                raise
            
            if not solution:
                raise Exception("Solvium returned empty solution")
            
            self.logger.debug(f"Solvium raw solution: {solution}")
            
            # Solvium может вернуть:
            # - Строку с cf_clearance напрямую
            # - Dict с данными
            if isinstance(solution, str):
                # Если вернулась строка - это cf_clearance
                self.logger.success(f"✅ Solvium cf_clearance: {solution[:30]}...")
                return {
                    "cf_clearance": solution,
                    "user_agent": "",
                    "cookies": {"cf_clearance": solution}
                }
            elif isinstance(solution, dict):
                # Если dict - парсим результат
                return self._parse_solvium_result(solution)
            else:
                raise Exception(f"Unexpected solution type: {type(solution)}")
                
        except Exception as e:
            self.logger.error(f"Solvium cf_clearance() failed: {e}")
            raise

    def _parse_solvium_result(self, result: dict) -> Optional[Dict[str, str]]:
        """
        Парсинг результата от Solvium.
        
        Solvium может вернуть:
        - cf_clearance напрямую
        - cookies dict/list
        - user_agent
        """
        cf_clearance = result.get("cf_clearance")
        user_agent = result.get("user_agent", result.get("userAgent", ""))
        
        # Собираем все cookies
        all_cookies = {}
        
        cookies = result.get("cookies", {})
        if isinstance(cookies, list):
            for cookie in cookies:
                name = cookie.get("name")
                value = cookie.get("value")
                if name and value:
                    all_cookies[name] = value
        elif isinstance(cookies, dict):
            all_cookies = cookies
        
        # Если cf_clearance не в результате напрямую, ищем в cookies
        if not cf_clearance and "cf_clearance" in all_cookies:
            cf_clearance = all_cookies["cf_clearance"]
        
        # Добавляем cf_clearance в cookies если его там нет
        if cf_clearance and "cf_clearance" not in all_cookies:
            all_cookies["cf_clearance"] = cf_clearance
        
        if not cf_clearance:
            self.logger.error(f"Solvium: no cf_clearance in result: {result}")
            return None
        
        self.logger.success(f"✅ Solvium cf_clearance: {cf_clearance[:30]}...")
        if user_agent:
            self.logger.info(f"   User-Agent: {user_agent[:50]}...")
        self.logger.info(f"   Total cookies: {len(all_cookies)}")
        
        return {
            "cf_clearance": cf_clearance,
            "user_agent": user_agent,
            "cookies": all_cookies
        }

    def _convert_proxy_to_solvium_format(self, proxy: Optional[str]) -> Optional[str]:
        """
        Конвертация прокси в формат Solvium: http://user:pass@host:port
        
        Solvium принимает стандартный формат URL прокси.
        """
        if not proxy:
            return None
        
        parsed = self._parse_proxy(proxy)
        if not parsed:
            return None
        
        # Формат: http://user:pass@host:port или http://host:port
        scheme = parsed.get('type', 'http')
        host = parsed['host']
        port = parsed['port']
        
        if parsed.get('username') and parsed.get('password'):
            return f"{scheme}://{parsed['username']}:{parsed['password']}@{host}:{port}"
        else:
            return f"{scheme}://{host}:{port}"

    async def _solve_cloudflare_2captcha(
        self,
        page_url: str,
        proxy: Optional[str] = None
    ) -> Optional[Dict[str, str]]:
        """Решение Cloudflare через 2Captcha (fallback на Turnstile token)"""
        token = await self._solve_2captcha(page_url, proxy)
        if token:
            return {"cf_clearance": token, "user_agent": ""}
        return None

    async def _solve_cloudflare_anticaptcha(
        self,
        page_url: str,
        proxy: Optional[str] = None
    ) -> Optional[Dict[str, str]]:
        """Решение Cloudflare через AntiCaptcha (fallback на Turnstile token)"""
        token = await self._solve_anticaptcha(page_url, proxy)
        if token:
            return {"cf_clearance": token, "user_agent": ""}
        return None

    async def _solve_capsolver(
        self,
        page_url: str,
        proxy: Optional[str] = None
    ) -> Optional[str]:
        """Решение через Capsolver API"""
        config = CAPTCHA_SERVICES['capsolver']
        create_url = f"{config['base_url']}/createTask"
        result_url = f"{config['base_url']}/getTaskResult"

        # Формируем задачу
        task = {
            "type": "AntiTurnstileTaskProxyLess",
            "websiteURL": page_url,
            "websiteKey": self.sitekey,
        }

        # Добавляем прокси если есть
        if proxy:
            task["type"] = "AntiTurnstileTask"
            proxy_parts = self._parse_proxy(proxy)
            if proxy_parts:
                task.update({
                    "proxyType": proxy_parts['type'],
                    "proxyAddress": proxy_parts['host'],
                    "proxyPort": proxy_parts['port'],
                })
                if proxy_parts.get('username'):
                    task["proxyLogin"] = proxy_parts['username']
                    task["proxyPassword"] = proxy_parts.get('password', '')

        async with AsyncSession(impersonate="chrome131", verify=False, timeout=60) as session:
            # Создаем задачу
            resp = await session.post(create_url, json={
                "clientKey": self.api_key,
                "task": task
            })
            data = resp.json()

            if data.get("errorId", 0) != 0:
                error_desc = data.get('errorDescription', 'Unknown error')
                
                # Специальная обработка ошибки подключения к прокси
                if 'proxy' in error_desc.lower() and ('connect' in error_desc.lower() or 'failed' in error_desc.lower()):
                    self.logger.error(
                        f"Capsolver proxy connection failed. "
                        f"Your proxy provider likely requires IP whitelist. "
                        f"Solution: Add Capsolver server IPs to your proxy whitelist, "
                        f"or disable IP whitelist in NodeMaven settings."
                    )
                
                raise Exception(f"Capsolver create task error: {error_desc}")

            task_id = data.get("taskId")
            if not task_id:
                raise Exception("No taskId in Capsolver response")

            # Ждем результат
            start_time = asyncio.get_event_loop().time()
            while True:
                if asyncio.get_event_loop().time() - start_time > self.timeout:
                    raise TimeoutError("Capsolver timeout")

                await asyncio.sleep(3)

                resp = await session.post(result_url, json={
                    "clientKey": self.api_key,
                    "taskId": task_id
                })
                result = resp.json()

                if result.get("errorId", 0) != 0:
                    raise Exception(f"Capsolver error: {result.get('errorDescription')}")

                status = result.get("status")
                if status == "ready":
                    solution = result.get("solution", {})
                    return solution.get("token")
                elif status == "failed":
                    raise Exception("Capsolver task failed")

    async def _solve_2captcha(
        self,
        page_url: str,
        proxy: Optional[str] = None
    ) -> Optional[str]:
        """Решение через 2Captcha API"""
        config = CAPTCHA_SERVICES['2captcha']

        # Параметры запроса
        params = {
            "key": self.api_key,
            "method": "turnstile",
            "sitekey": self.sitekey,
            "pageurl": page_url,
            "json": 1
        }

        # Добавляем прокси если есть
        if proxy:
            proxy_parts = self._parse_proxy(proxy)
            if proxy_parts:
                proxy_str = f"{proxy_parts['host']}:{proxy_parts['port']}"
                if proxy_parts.get('username'):
                    proxy_str = f"{proxy_parts['username']}:{proxy_parts.get('password', '')}@{proxy_str}"
                params["proxy"] = proxy_str
                params["proxytype"] = proxy_parts['type'].upper()

        async with AsyncSession(impersonate="chrome131", verify=False, timeout=60) as session:
            # Отправляем задачу
            resp = await session.post(f"{config['base_url']}/in.php", data=params)
            data = resp.json()

            if data.get("status") != 1:
                raise Exception(f"2Captcha error: {data.get('request')}")

            task_id = data.get("request")

            # Ждем результат
            start_time = asyncio.get_event_loop().time()
            await asyncio.sleep(10)  # 2captcha рекомендует ждать 10 сек

            while True:
                if asyncio.get_event_loop().time() - start_time > self.timeout:
                    raise TimeoutError("2Captcha timeout")

                resp = await session.get(
                    f"{config['base_url']}/res.php",
                    params={
                        "key": self.api_key,
                        "action": "get",
                        "id": task_id,
                        "json": 1
                    }
                )
                result = resp.json()

                if result.get("status") == 1:
                    return result.get("request")
                elif result.get("request") == "CAPCHA_NOT_READY":
                    await asyncio.sleep(5)
                else:
                    raise Exception(f"2Captcha error: {result.get('request')}")

    async def _solve_anticaptcha(
        self,
        page_url: str,
        proxy: Optional[str] = None
    ) -> Optional[str]:
        """Решение через AntiCaptcha API"""
        config = CAPTCHA_SERVICES['anti-captcha']
        create_url = f"{config['base_url']}/createTask"
        result_url = f"{config['base_url']}/getTaskResult"

        # Формируем задачу
        task = {
            "type": "TurnstileTaskProxyless",
            "websiteURL": page_url,
            "websiteKey": self.sitekey,
        }

        # Добавляем прокси если есть
        if proxy:
            task["type"] = "TurnstileTask"
            proxy_parts = self._parse_proxy(proxy)
            if proxy_parts:
                task.update({
                    "proxyType": proxy_parts['type'],
                    "proxyAddress": proxy_parts['host'],
                    "proxyPort": int(proxy_parts['port']),
                })
                if proxy_parts.get('username'):
                    task["proxyLogin"] = proxy_parts['username']
                    task["proxyPassword"] = proxy_parts.get('password', '')

        async with AsyncSession(impersonate="chrome131", verify=False, timeout=60) as session:
            # Создаем задачу
            resp = await session.post(create_url, json={
                "clientKey": self.api_key,
                "task": task
            })
            data = resp.json()

            if data.get("errorId", 0) != 0:
                raise Exception(f"AntiCaptcha error: {data.get('errorDescription')}")

            task_id = data.get("taskId")
            if not task_id:
                raise Exception("No taskId in AntiCaptcha response")

            # Ждем результат
            start_time = asyncio.get_event_loop().time()
            while True:
                if asyncio.get_event_loop().time() - start_time > self.timeout:
                    raise TimeoutError("AntiCaptcha timeout")

                await asyncio.sleep(3)

                resp = await session.post(result_url, json={
                    "clientKey": self.api_key,
                    "taskId": task_id
                })
                result = resp.json()

                if result.get("errorId", 0) != 0:
                    raise Exception(f"AntiCaptcha error: {result.get('errorDescription')}")

                status = result.get("status")
                if status == "ready":
                    solution = result.get("solution", {})
                    return solution.get("token")

    def _convert_proxy_to_capsolver_format(self, proxy: Optional[str]) -> Optional[str]:
        """
        Конвертация прокси в формат Capsolver: ip:port:user:pass
        
        Входные форматы:
        - http://user:pass@ip:port
        - http://ip:port
        - user:pass@ip:port
        - ip:port:user:pass (уже в формате Capsolver)
        - ip:port
        
        Выходной формат: ip:port:user:pass или ip:port
        """
        if not proxy:
            return None
        
        # Парсим стандартный формат (он поддерживает все форматы)
        parsed = self._parse_proxy(proxy)
        if not parsed:
            return None
        
        # Формат Capsolver: ip:port:user:pass
        if parsed.get('username') and parsed.get('password'):
            return f"{parsed['host']}:{parsed['port']}:{parsed['username']}:{parsed['password']}"
        else:
            return f"{parsed['host']}:{parsed['port']}"

    def _parse_proxy(self, proxy: str) -> Optional[Dict[str, Any]]:
        """
        Парсинг прокси строки в компоненты.

        Поддерживаемые форматы:
        - http://ip:port
        - http://user:pass@ip:port
        - socks5://ip:port
        - ip:port (подразумевается http)
        - ip:port:user:pass (формат Capsolver/многих провайдеров)
        """
        if not proxy:
            return None

        result = {
            'type': 'http',
            'host': '',
            'port': '',
            'username': None,
            'password': None
        }

        # Убираем схему если есть
        if '://' in proxy:
            scheme, rest = proxy.split('://', 1)
            result['type'] = scheme.lower()
            if result['type'] == 'https':
                result['type'] = 'http'
        else:
            rest = proxy

        # Проверяем формат ip:port:user:pass (4 части, нет @)
        if '@' not in rest:
            parts = rest.split(':')
            if len(parts) == 4:
                # Формат: ip:port:user:pass
                result['host'] = parts[0]
                result['port'] = parts[1]
                result['username'] = parts[2]
                result['password'] = parts[3]
                return result
            elif len(parts) == 2:
                # Формат: ip:port
                result['host'] = parts[0]
                result['port'] = parts[1]
                return result
        
        # Стандартный формат с @: user:pass@ip:port
        if '@' in rest:
            auth, hostport = rest.rsplit('@', 1)
            if ':' in auth:
                result['username'], result['password'] = auth.split(':', 1)
            else:
                result['username'] = auth
        else:
            hostport = rest

        # Извлекаем host:port
        if ':' in hostport:
            result['host'], result['port'] = hostport.rsplit(':', 1)
        else:
            result['host'] = hostport
            result['port'] = '80'

        return result

    async def get_balance(self) -> Optional[float]:
        """Получить баланс аккаунта сервиса капчи"""
        try:
            if self.service == CaptchaService.SOLVIUM:
                return await self._get_balance_solvium()
            elif self.service == CaptchaService.CAPSOLVER:
                return await self._get_balance_capsolver()
            elif self.service == CaptchaService.TWO_CAPTCHA:
                return await self._get_balance_2captcha()
            elif self.service == CaptchaService.ANTI_CAPTCHA:
                return await self._get_balance_anticaptcha()
        except Exception as e:
            self.logger.error(f"Failed to get captcha balance: {e}")
            return None

    async def _get_balance_solvium(self) -> Optional[float]:
        """Баланс Solvium (если есть API для этого)"""
        # Solvium пока не имеет публичного API баланса в документации
        # Возвращаем None - баланс можно проверить в Telegram боте
        self.logger.debug("Solvium balance check not available via API. Check @solvium_crypto_bot")
        return None

    async def _get_balance_capsolver(self) -> Optional[float]:
        """Баланс Capsolver"""
        config = CAPTCHA_SERVICES['capsolver']
        async with AsyncSession(impersonate="chrome131", verify=False, timeout=30) as session:
            resp = await session.post(
                f"{config['base_url']}/getBalance",
                json={"clientKey": self.api_key}
            )
            data = resp.json()
            if data.get("errorId", 0) == 0:
                return data.get("balance")
        return None

    async def _get_balance_2captcha(self) -> Optional[float]:
        """Баланс 2Captcha"""
        config = CAPTCHA_SERVICES['2captcha']
        async with AsyncSession(impersonate="chrome131", verify=False, timeout=30) as session:
            resp = await session.get(
                f"{config['base_url']}/res.php",
                params={
                    "key": self.api_key,
                    "action": "getbalance",
                    "json": 1
                }
            )
            data = resp.json()
            if data.get("status") == 1:
                return float(data.get("request", 0))
        return None

    async def _get_balance_anticaptcha(self) -> Optional[float]:
        """Баланс AntiCaptcha"""
        config = CAPTCHA_SERVICES['anti-captcha']
        async with AsyncSession(impersonate="chrome131", verify=False, timeout=30) as session:
            resp = await session.post(
                f"{config['base_url']}/getBalance",
                json={"clientKey": self.api_key}
            )
            data = resp.json()
            if data.get("errorId", 0) == 0:
                return data.get("balance")
        return None
