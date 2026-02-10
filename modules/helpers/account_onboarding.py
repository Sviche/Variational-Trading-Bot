"""
Account Onboarding - Регистрация новых аккаунтов для Variational Protocol

Процесс онбординга:
1. Решение Cloudflare Turnstile captcha
2. Валидация реферального кода
3. SIWE авторизация (Sign-In with Ethereum)
4. Применение реферального кода
5. Опциональный автодепозит через EIP-712 Permit
"""

import asyncio
import random
import os
import re
from typing import Optional, Dict, Any, List, Tuple
from datetime import datetime

from modules.core.logger import setup_logger
from modules.core.variational_client import VariationalClient
# from modules.helpers.captcha_solver import CaptchaSolver  # НЕ ИСПОЛЬЗУЕТСЯ
from modules.data.database import DatabaseManager

from settings import (
    REFERRAL_CODE,
    DELAYS
)


class AccountOnboarding:
    """
    Менеджер онбординга аккаунтов для Variational.

    Обрабатывает:
    - Cloudflare challenge (captcha)
    - SIWE авторизацию
    - Применение реферального кода
    - Автодепозит (опционально)

    Usage:
        onboarding = AccountOnboarding(db=db_manager)
        result = await onboarding.onboard_account(
            eth_private_key="0x...",
            proxy="http://user:pass@ip:port"
        )
    """

    def __init__(
        self,
        db: DatabaseManager,
        logger=None,
        referral_code: Optional[str] = None
    ):
        """
        Инициализация менеджера онбординга.

        Args:
            db: Менеджер базы данных
            logger: Логгер
            referral_code: Реферальный код для применения
        """
        self.db = db
        self.logger = logger or setup_logger()
        self.referral_code = referral_code or REFERRAL_CODE

        # === КАПЧА НЕ НУЖНА - Variational API работает без cf_clearance ===
        # Если Cloudflare начнет блокировать - раскомментируй блок ниже
        # self.captcha_solver: Optional[CaptchaSolver] = None
        # if CAPTCHA_ENABLED and self.captcha_api_key:
        #     self.captcha_solver = CaptchaSolver(
        #         api_key=self.captcha_api_key,
        #         logger=self.logger
        #     )
        #     self.logger.info("Captcha solver enabled (Cloudflare bypass)")
        # else:
        #     self.logger.warning("⚠️  Captcha solver DISABLED - will try login without cf_clearance")

    # AUTO_DEPOSIT функциональность отключена (не работает)
    # def disable_auto_deposit_in_settings(self) -> bool:
    #     """Отключить AUTO_DEPOSIT в settings.py после успешного пополнения.
    #     
    #     Returns:
    #         True если файл успешно изменен
    #     """
    #     settings_path = "settings.py"
    #     
    #     if not os.path.exists(settings_path):
    #         self.logger.warning(f"Settings file not found: {settings_path}")
    #         return False
    #     
    #     try:
    #         # Читаем файл
    #         with open(settings_path, 'r', encoding='utf-8') as f:
    #             content = f.read()
    #         
    #         # Ищем строку 'enabled': True в секции AUTO_DEPOSIT и меняем на False
    #         # Используем регулярное выражение для точного поиска
    #         pattern = r"(AUTO_DEPOSIT\s*=\s*\{[^}]*'enabled'\s*:\s*)True"
    #         replacement = r"\1False"
    #         
    #         new_content = re.sub(pattern, replacement, content)
    #         
    #         # Проверяем что замена произошла
    #         if new_content == content:
    #             self.logger.debug("AUTO_DEPOSIT already disabled or pattern not found")
    #             return False
    #         
    #         # Записываем обратно
    #         with open(settings_path, 'w', encoding='utf-8') as f:
    #             f.write(new_content)
    #         
    #         self.logger.info("AUTO_DEPOSIT automatically disabled in settings.py")
    #         return True
    #         
    #     except Exception as e:
    #         self.logger.error(f"Failed to disable AUTO_DEPOSIT in settings.py: {e}")
    #         return False

    async def onboard_account(
        self,
        eth_private_key: str,
        proxy: Optional[str] = None,
        apply_referral: bool = True,
        auto_deposit: bool = False,
        deposit_amount: Optional[float] = None,
        account_number: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Полный онбординг одного аккаунта.

        Args:
            eth_private_key: Приватный ключ ETH
            proxy: Прокси для аккаунта
            apply_referral: Применять ли реферальный код
            auto_deposit: Выполнять ли автодепозит
            deposit_amount: Сумма депозита (если не указана - рандом из настроек)

        Returns:
            Dict с результатом:
            {
                "success": bool,
                "address": str,
                "account_name": str,
                "registered": bool,
                "referral_applied": bool,
                "deposited": bool,
                "deposit_amount": float,
                "error": str or None
            }
        """
        result = {
            "success": False,
            "address": "",
            "account_name": "",
            "registered": False,
            "referral_applied": False,
            "deposited": False,
            "deposit_amount": 0,
            "error": None
        }

        client: Optional[VariationalClient] = None

        try:
            # Создаем клиент
            client = VariationalClient(
                eth_private_key=eth_private_key,
                proxy=proxy,
                logger=self.logger
            )

            result["address"] = client.eth_address
            
            # Генерируем имя аккаунта на основе порядкового номера
            # Формат: account_0001, account_0002, ..., account_9999
            if account_number is None:
                account_number = self.db.get_next_account_number()
            result["account_number"] = account_number
            result["account_name"] = f"account_{account_number:04d}"

            self.logger.info(
                f"Starting onboarding | {result['account_name']} | address={client.eth_address[:10]}..."
            )

            # === КАПЧА НЕ НУЖНА - Variational API работает без Cloudflare cookies ===
            # Если в будущем Cloudflare начнет блокировать - раскомментируй блок ниже
            # # Шаг 1: Решаем Cloudflare challenge для получения cf_clearance + userAgent
            # cf_clearance = None
            # cf_user_agent = None
            # cfbm_cookie = None  # Cloudflare bot management cookie
            # cfuvid_cookie = None  # Cloudflare unique visitor ID
            # if self.captcha_solver:
            #     self.logger.debug("Solving Cloudflare challenge...")
            #     captcha_result = await self.captcha_solver.solve_turnstile(proxy=proxy)
            #     if captcha_result:
            #         cf_clearance = captcha_result.get("cf_clearance")
            #         cf_user_agent = captcha_result.get("user_agent")
            #         
            #         # Извлекаем ВСЕ cookies от Capsolver
            #         all_cookies = captcha_result.get("cookies", {})
            #         cfbm_cookie = all_cookies.get("__cf_bm")
            #         cfuvid_cookie = all_cookies.get("__cfuvid")
            #         
            #         self.logger.debug(f"Captcha solved, proceeding with login... (userAgent: {cf_user_agent[:30] if cf_user_agent else 'none'}...)")
            #         self.logger.debug(f"Got cookies: cf_clearance={bool(cf_clearance)}, __cf_bm={bool(cfbm_cookie)}, __cfuvid={bool(cfuvid_cookie)}")
            #     else:
            #         self.logger.warning("Captcha solving failed, trying to login anyway...")

            # Шаг 2: Рандомная задержка (anti-detection)
            delay_range = DELAYS.get('between_orders', [1, 3])
            if isinstance(delay_range, list) and len(delay_range) >= 2:
                delay = random.uniform(delay_range[0], delay_range[1])
            else:
                delay = random.uniform(1, 3)
            await asyncio.sleep(delay)

            # Шаг 3: SIWE авторизация (реферальный код передается в login)
            login_success = await client.login(
                referral_code=self.referral_code if (apply_referral and self.referral_code) else None
            )

            if not login_success:
                result["error"] = "Login failed"
                return result
            
            # === Cloudflare cookies НЕ НУЖНЫ - закомментировано ===
            # if cfbm_cookie:
            #     client.cfbm_cookie = cfbm_cookie
            # if cfuvid_cookie:
            #     client.cfuvid_cookie = cfuvid_cookie

            result["registered"] = True

            # Реферальный код применён автоматически при логине (если был передан)
            if apply_referral and self.referral_code:
                result["referral_applied"] = True
                self.logger.success(f"Referral code applied during login | code={self.referral_code}")

            # Сохраняем в БД
            self.db.save_account(
                name=result["account_name"],
                account_number=result.get("account_number"),
                eth_address=client.eth_address,
                eth_private_key=eth_private_key,
                proxy=proxy,
                jwt_token=client.jwt_token,
                jwt_expires_at=(
                    client.jwt_expires_at.isoformat()
                    if client.jwt_expires_at else None
                ),
                # Cloudflare cookies НЕ НУЖНЫ - оставляем None
                cf_clearance=None,
                cfbm_cookie=None,
                cfuvid_cookie=None,
                cf_user_agent=None,
                is_registered=1,
                referral_applied=1 if (apply_referral and self.referral_code) else 0,
                referral_code=self.referral_code if (apply_referral and self.referral_code) else None
            )

            # Шаг 5: Автодепозит (ОТКЛЮЧЕН - функция не работает)
            # AUTO_DEPOSIT функциональность закомментирована
            # skip_deposit = True  # Всегда пропускаем депозит
            # 
            # if skip_deposit:
            #     self.logger.info(f"Skipping deposit (auto-deposit disabled) | address={client.eth_address[:10]}...")
            # elif auto_deposit:
            #     await asyncio.sleep(random.uniform(2, 4))
            # 
            #     # Определяем сумму депозита
            #     if deposit_amount is None:
            #         deposit_amount = random.uniform(5, 10)
            #         # Округляем до 2 знаков
            #         deposit_amount = round(deposit_amount, 2)
            
            # Пропускаем автодепозит (не работает)
            self.logger.debug(f"Auto-deposit skipped (disabled) | address={client.eth_address[:10]}...")
            
            if False:  # Закомментированная логика депозита
                await asyncio.sleep(random.uniform(2, 4))
                if deposit_amount is None:
                    deposit_amount = round(random.uniform(5, 10), 2)

                try:
                    # Просто пытаемся сделать депозит (капча не нужна)
                    deposit_success = await client.deposit_with_permit(deposit_amount)
                    
                    # === БЛОК РЕШЕНИЯ КАПЧИ ПРИ ДЕПОЗИТЕ ЗАКОММЕНТИРОВАН ===
                    # Cloudflare не блокирует депозиты - капча не нужна
                    # try:
                    #     deposit_success = await client.deposit_with_permit(deposit_amount)
                    # except Exception as deposit_err:
                    #     if "Cloudflare challenge" in str(deposit_err) and self.captcha_solver:
                    #         self.logger.info("Deposit blocked by Cloudflare, refreshing cf_clearance...")
                    #         deposit_captcha_result = await self.captcha_solver.solve_turnstile(proxy=proxy)
                    #         if deposit_captcha_result:
                    #             new_cf_clearance = deposit_captcha_result.get("cf_clearance")
                    #             new_cf_user_agent = deposit_captcha_result.get("user_agent")
                    #             # ... обновление cookies ...
                    #             deposit_success = await client.deposit_with_permit(deposit_amount)
                    #         else:
                    #             raise deposit_err
                    #     else:
                    #         raise deposit_err

                    if deposit_success:
                        result["deposited"] = True
                        result["deposit_amount"] = deposit_amount

                        self.db.update_deposit(
                            name=result["account_name"],
                            amount=deposit_amount
                        )

                except Exception as e:
                    self.logger.warning(
                        f"Auto-deposit failed | amount=${deposit_amount} | error={e}"
                    )

            # Отмечаем приватный ключ как зарегистрированный
            self.db.mark_key_as_onboarded(eth_private_key, result["account_name"])

            result["success"] = True

            self.logger.success(
                f"Onboarding complete | address={client.eth_address[:10]}... | "
                f"referral={result['referral_applied']} | "
                f"deposit=${result['deposit_amount']}"
            )

        except Exception as e:
            result["error"] = str(e)
            self.logger.error(
                f"Onboarding failed | address={result.get('address', 'unknown')[:10]}... | "
                f"error={e}"
            )

        finally:
            if client:
                await client.close()

        return result

    async def onboard_batch(
        self,
        accounts: List[Dict[str, Any]],
        max_concurrent: int = 3
    ) -> List[Dict[str, Any]]:
        """
        Онбординг нескольких аккаунтов с ограничением параллелизма.

        Args:
            accounts: Список аккаунтов [{eth_private_key, proxy}, ...]
            max_concurrent: Макс. кол-во параллельных онбордингов

        Returns:
            Список результатов
        """
        semaphore = asyncio.Semaphore(max_concurrent)
        results = []

        # Генерируем номера аккаунтов последовательно ПЕРЕД параллельным запуском
        # чтобы избежать race condition в get_next_account_number()
        start_number = self.db.get_next_account_number()
        for i, account in enumerate(accounts):
            account['account_number'] = start_number + i

        async def onboard_with_semaphore(account: Dict[str, Any]) -> Dict[str, Any]:
            async with semaphore:
                # Добавляем рандомную задержку между аккаунтами
                delay_range = DELAYS.get('between_accounts', [3, 10])
                if isinstance(delay_range, list) and len(delay_range) >= 2:
                    delay = random.uniform(delay_range[0], delay_range[1])
                else:
                    delay = random.uniform(3, 10)
                await asyncio.sleep(delay)

                return await self.onboard_account(
                    eth_private_key=account['eth_private_key'],
                    proxy=account.get('proxy'),
                    account_number=account.get('account_number')
                )

        # Запускаем все таски
        tasks = [onboard_with_semaphore(acc) for acc in accounts]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Обрабатываем исключения
        processed_results = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                processed_results.append({
                    "success": False,
                    "address": accounts[i].get('eth_private_key', '')[:10],
                    "error": str(result)
                })
            else:
                processed_results.append(result)

        return processed_results

    async def onboard_from_files(
        self,
        private_keys_file: str = "user_data/private_keys.txt",
        proxies_file: str = "user_data/proxies.txt"
    ) -> Tuple[int, int]:
        """
        Онбординг аккаунтов из файлов.

        Args:
            private_keys_file: Путь к файлу с приватными ключами
            proxies_file: Путь к файлу с прокси

        Returns:
            Tuple[успешных, всего]
        """
        # Синхронизируем ключи с БД
        stats = self.db.sync_private_keys_from_file(
            private_keys_file=private_keys_file,
            proxies_file=proxies_file
        )

        self.logger.info(
            f"Private keys synced | total={stats['total']} | "
            f"new={stats['new']} | existing={stats['existing']}"
        )

        # Получаем незарегистрированные ключи
        unonboarded = self.db.get_unonboarded_keys()

        if not unonboarded:
            self.logger.info("All accounts are already onboarded")
            return (0, 0)

        self.logger.info(f"Starting onboarding for {len(unonboarded)} accounts...")

        # Готовим данные для батч-онбординга
        accounts = [
            {
                'eth_private_key': key['eth_private_key'],
                'proxy': key.get('proxy')
            }
            for key in unonboarded
        ]

        # Запускаем онбординг
        results = await self.onboard_batch(accounts)

        # Считаем статистику
        successful = sum(1 for r in results if r.get('success', False))
        deposited = sum(1 for r in results if r.get('deposited', False))
        total = len(results)

        self.logger.info(
            f"Onboarding complete | successful={successful}/{total} | deposited={deposited}"
        )

        # AUTO_DEPOSIT функциональность отключена
        # if deposited > 0:
        #     self.logger.info(f"Accounts deposited: {deposited}. Disabling AUTO_DEPOSIT...")
        #     self.disable_auto_deposit_in_settings()

        return (successful, total)

    async def deposit_registered_accounts(
        self,
        max_concurrent: int = 3
    ) -> Tuple[int, int]:
        """
        Пополнить зарегистрированные аккаунты без депозита.

        Args:
            max_concurrent: Макс. кол-во параллельных операций

        Returns:
            Tuple[успешных пополнений, всего аккаунтов]
        """
        # AUTO_DEPOSIT функциональность отключена (не работает)
        self.logger.info("Auto-deposit disabled (function not working)")
        return (0, 0)
        
        # Закомментированная логика:
        # # Получаем зарегистрированные аккаунты без депозита
        # accounts_without_deposit = self.db.get_registered_accounts_without_deposit()

        if not accounts_without_deposit:
            self.logger.info("All registered accounts already have deposits")
            return (0, 0)

        self.logger.info(f"Found {len(accounts_without_deposit)} registered accounts without deposit")

        semaphore = asyncio.Semaphore(max_concurrent)
        results = []

        async def deposit_with_semaphore(account: Dict[str, Any]) -> Dict[str, Any]:
            async with semaphore:
                # Добавляем рандомную задержку между аккаунтами
                delay_range = DELAYS.get('between_accounts', [3, 10])
                if isinstance(delay_range, list) and len(delay_range) >= 2:
                    delay = random.uniform(delay_range[0], delay_range[1])
                else:
                    delay = random.uniform(3, 10)
                await asyncio.sleep(delay)

                return await self._deposit_single_account(account)

        # Запускаем все таски
        tasks = [deposit_with_semaphore(acc) for acc in accounts_without_deposit]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Обрабатываем исключения
        processed_results = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                processed_results.append({
                    "success": False,
                    "deposited": False,
                    "address": accounts_without_deposit[i].get('eth_address', 'unknown'),
                    "error": str(result)
                })
            else:
                processed_results.append(result)

        # Считаем статистику
        deposited = sum(1 for r in processed_results if r.get('deposited', False))
        total = len(processed_results)

        self.logger.info(
            f"Deposit operation complete | deposited={deposited}/{total}"
        )

        # Если хотя бы один аккаунт был успешно пополнен - отключаем AUTO_DEPOSIT
        if deposited > 0 and AUTO_DEPOSIT.get('enabled', False):
            self.logger.info(f"Accounts deposited: {deposited}. Disabling AUTO_DEPOSIT...")
            self.disable_auto_deposit_in_settings()

        return (deposited, total)

    async def _deposit_single_account(self, account: Dict[str, Any]) -> Dict[str, Any]:
        """
        Пополнить один зарегистрированный аккаунт.

        Args:
            account: Данные аккаунта из БД

        Returns:
            Dict с результатом
        """
        result = {
            "success": False,
            "deposited": False,
            "address": account.get('eth_address', ''),
            "account_name": account.get('name', ''),
            "deposit_amount": 0,
            "error": None
        }

        client: Optional[VariationalClient] = None

        try:
            # Создаем клиент из данных аккаунта
            client = VariationalClient.from_db_account(account, self.logger)

            result["address"] = client.eth_address
            result["account_name"] = account.get('name', '')

            self.logger.info(
                f"Starting deposit | {result['account_name']} | address={client.eth_address[:10]}..."
            )

            # Проверяем валидность JWT, если нужно - обновляем
            if not client.is_authenticated:
                self.logger.info(f"JWT expired, re-authenticating | {result['account_name']}")
                
                # Пытаемся залогиниться снова
                login_success = await client.login(
                    cf_clearance=account.get('cf_clearance'),
                    cf_user_agent=account.get('cf_user_agent')
                )

                if not login_success:
                    result["error"] = "Re-authentication failed"
                    return result

                # Обновляем JWT в БД
                creds = client.get_credentials()
                self.db.update_jwt(
                    name=result['account_name'],
                    jwt_token=creds['jwt_token'],
                    jwt_expires_at=creds['jwt_expires_at']
                )

            # Определяем сумму депозита
            amount_range = AUTO_DEPOSIT.get('amount_range', [5, 10])
            deposit_amount = random.uniform(amount_range[0], amount_range[1])
            deposit_amount = round(deposit_amount, 2)

            # Выполняем депозит
            try:
                deposit_success = await client.deposit_with_permit(deposit_amount)
            except Exception as deposit_err:
                # Cloudflare НЕ блокирует - просто логируем ошибку
                self.logger.warning(
                    f"Deposit failed | "
                    f"error={str(deposit_err)[:100]}"
                )
                raise deposit_err
                
                # === БЛОК РЕШЕНИЯ КАПЧИ ЗАКОММЕНТИРОВАН ===
                # Раньше здесь была логика решения капчи при блокировке Cloudflare
                # Оставлена на случай если в будущем понадобится
                # if "Cloudflare challenge" in str(deposit_err) and self.captcha_solver:
                #     self.logger.info("Deposit blocked by Cloudflare, refreshing cf_clearance...")
                #     captcha_result = await self.captcha_solver.solve_turnstile(proxy=account.get('proxy'))
                #     # ... обновление cookies и повторная попытка ...

            if deposit_success:
                result["deposited"] = True
                result["deposit_amount"] = deposit_amount
                result["success"] = True

                # Обновляем БД
                self.db.update_deposit(
                    name=result['account_name'],
                    amount=deposit_amount
                )

                self.logger.success(
                    f"Deposit successful | {result['account_name']} | amount=${deposit_amount}"
                )
            else:
                result["error"] = "Deposit failed (unknown reason)"

        except Exception as e:
            result["error"] = str(e)
            self.logger.error(
                f"Deposit failed | {result.get('account_name', 'unknown')} | error={e}"
            )

        finally:
            if client:
                await client.close()

        return result

    async def check_account_status(
        self,
        eth_private_key: str,
        proxy: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Проверить статус аккаунта (зарегистрирован ли, есть ли баланс).

        Args:
            eth_private_key: Приватный ключ
            proxy: Прокси

        Returns:
            Dict со статусом
        """
        client = None
        status = {
            "address": "",
            "is_registered": False,
            "has_jwt": False,
            "jwt_valid": False,
            "balance": 0,
            "positions": [],
            "error": None
        }

        try:
            client = VariationalClient(
                eth_private_key=eth_private_key,
                proxy=proxy,
                logger=self.logger
            )

            status["address"] = client.eth_address

            # Проверяем аккаунт в БД
            db_account = self.db.get_account_by_address(client.eth_address)

            if db_account:
                status["is_registered"] = bool(db_account.get("is_registered"))
                status["has_jwt"] = bool(db_account.get("jwt_token"))

                # Восстанавливаем credentials из БД
                if db_account.get("jwt_token"):
                    client.jwt_token = db_account["jwt_token"]
                    if db_account.get("jwt_expires_at"):
                        try:
                            client.jwt_expires_at = datetime.fromisoformat(
                                db_account["jwt_expires_at"]
                            )
                        except:
                            pass

                    status["jwt_valid"] = client.is_authenticated

            # Если есть валидный JWT - получаем баланс
            if status["jwt_valid"]:
                try:
                    balance_data = await client.get_balance()
                    status["balance"] = float(balance_data.get("available", 0))

                    positions = await client.get_positions()
                    status["positions"] = positions

                except Exception as e:
                    status["error"] = f"API error: {e}"

        except Exception as e:
            status["error"] = str(e)

        finally:
            if client:
                await client.close()

        return status

    async def refresh_jwt_if_needed(
        self,
        account_name: str
    ) -> bool:
        """
        Обновить JWT токен если он истек или скоро истечет.

        Args:
            account_name: Имя аккаунта в БД

        Returns:
            True если токен валиден или обновлен
        """
        account = self.db.get_account(account_name)
        if not account:
            self.logger.error(f"Account not found: {account_name}")
            return False

        client = None
        try:
            client = VariationalClient.from_db_account(account, self.logger)

            # Проверяем нужно ли обновление
            if client.is_authenticated:
                # Проверяем скоро ли истечет (за 1 день до)
                if client.jwt_expires_at:
                    time_left = client.jwt_expires_at - datetime.now()
                    if time_left.days > 1:
                        return True

            # Нужно обновить - делаем re-login
            self.logger.info(f"Refreshing JWT for {account_name}...")

            login_success = await client.login(
                cf_clearance=account.get("cf_clearance")
            )

            if login_success:
                # Сохраняем новые credentials
                creds = client.get_credentials()
                self.db.update_jwt(
                    name=account_name,
                    jwt_token=creds["jwt_token"],
                    jwt_expires_at=creds["jwt_expires_at"]
                )
                return True

            return False

        except Exception as e:
            self.logger.error(f"JWT refresh failed for {account_name}: {e}")
            return False

        finally:
            if client:
                await client.close()
