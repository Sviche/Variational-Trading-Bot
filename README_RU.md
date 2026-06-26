# 🤖 Variational Bot

[![Python Version](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![Status](https://img.shields.io/badge/status-active-success.svg)](https://github.com/Sviche/Variational-Trading-Bot)
[![Platform](https://img.shields.io/badge/platform-Arbitrum-blue.svg)](https://arbitrum.io/)
[![Trading](https://img.shields.io/badge/trading-automated-orange.svg)](https://variational.io/)
[![Telegram Channel](https://img.shields.io/badge/Telegram-Channel-blue?logo=telegram)](https://t.me/sviche_crypto)
[![Telegram Chat](https://img.shields.io/badge/Telegram-Chat-blue?logo=telegram)](https://t.me/Sviche_Crypto_Chat)

> Профессиональный торговый бот для Variational Protocol (Arbitrum DEX) с автоматическим onboarding аккаунтов и hedge-стратегиями

**[🇬🇧 English version](README.md)**

---

## 🚀 Описание

**Variational Bot** — это мощный инструмент для автоматизированной торговли на Variational Protocol (Arbitrum), созданный для эффективного управления большим количеством аккаунтов с минимальными усилиями.

Бот использует пакетную обработку аккаунтов (batch trading) с автоматической балансировкой лонг/шорт позиций для снижения рисков и максимизации прибыли.

---

## 📱 Присоединяйтесь к сообществу

[![Telegram Channel](https://img.shields.io/badge/ПРИСОЕДИНИТЬСЯ-TELEGRAM_КАНАЛ-blue?style=for-the-badge&logo=telegram)](https://t.me/sviche_crypto)
[![Telegram Chat](https://img.shields.io/badge/ПРИСОЕДИНИТЬСЯ-TELEGRAM_ЧАТ-blue?style=for-the-badge&logo=telegram)](https://t.me/Sviche_Crypto_Chat)

---

## ✨ Ключевые преимущества

- 🎯 **Hedge-стратегия** — автоматическая балансировка лонгов и шортов (сумма лонгов = сумма шортов)
- ⚡ **Два режима торговли** — LIMIT (экономия на комиссиях) и MARKET (быстрое исполнение через quote-based flow)
- 🔄 **Гибридная архитектура** — Pool + Queue + Workers для масштабирования до 100+ аккаунтов
- 🛡️ **Автоматический onboarding** — регистрация аккаунтов через SIWE одной командой
- 📊 **Real-time данные** — REST API для мгновенных цен с кэшированием
- 🎮 **Graceful Shutdown** — безопасное завершение при Ctrl+C с автоматическим закрытием позиций
- 💾 **SQLite база данных** — безопасное хранение credentials и статистики
- 🔁 **Retry-логика** — автоматические повторы при сбоях (exponential backoff)

---

## 🛠️ Основные возможности

### Торговые функции
- ✅ Торговля пачками аккаунтов (3+ аккаунтов в батче)
- ✅ Лимитные ордера с адаптивным offset и retry-логикой (до 5 попыток)
- ✅ Маркет-ордера через quote → accept flow для быстрого исполнения
- ✅ Автоматическое управление позициями (TP/SL/время)
- ✅ Поддержка 50+ торговых пар Variational

### Масштабирование
- ✅ Динамическое формирование батчей из пула аккаунтов
- ✅ Балансировка нагрузки между аккаунтами (cooldown система)
- ✅ Параллельная обработка через Worker Pool
- ✅ Масштабирование до 100+ аккаунтов

### Автоматизация
- ✅ Автоматический onboarding аккаунтов через SIWE (Sign-In with Ethereum)
- ✅ Синхронизация приватных ключей с БД при старте
- ✅ Автоматическое решение Cloudflare challenge (интеграция с captcha-сервисами)
- ✅ Автоматическое применение реферального кода

---

## ⚙️ Быстрый старт

### 1. Установка зависимостей

```bash
python -m venv venv

.\venv\Scripts\activate.bat

pip install -r requirements.txt

# OR

git clone https://github.com/Sviche/Variational-Trading-Bot.git

cd Variational-Trading-Bot

pip install -r requirements.txt
```

### 2. Настройка
Создайте файлы конфигурации из шаблонов в `user_data/`:
- `user_data/private_keys.example.txt` → `user_data/private_keys.txt`
- `user_data/proxies.example.txt` → `user_data/proxies.txt`
- `user_data/referral_codes.example.txt` → `user_data/referral_codes.txt` (опционально)

Затем заполните:
- `user_data/private_keys.txt` — ваши Ethereum приватные ключи
- `user_data/proxies.txt` — прокси для каждого аккаунта
- Отредактируйте `settings.py` при необходимости

### 3. Пополните баланс Variational для каждого кошелька

Вручную для каждого аккаунта пополните USDC балансы на Arbitrum

### 4. Запуск
```bash
python main.py
```

**Вот и всё!** При первом запуске произойдет автоматический onboarding всех аккаунтов, и бот начнет торговать.

> **Примечание:** Полная инструкция по установке доступна в [INSTALL.md](INSTALL.md)

---

## 📖 Документация

- 📦 [**Installation Guide**](INSTALL.md) — детальная инструкция по установке
- 💬 По вопросам и поддержке обращайтесь в [Telegram Чат](https://t.me/Sviche_Crypto_Chat)

---

## 📋 Требования

- Python 3.10 или выше
- Ethereum приватные ключи
- HTTP/SOCKS5 прокси (один на аккаунт)
- Минимум 3 аккаунта для работы в batch режиме
- USDC баланс на Arbitrum для каждого кошелька

---

## 🏗️ Архитектура

```
Account Pool (100 аккаунтов)
    ↓
Batch Generator (создает задачи каждые 5s)
    ↓
Task Queue (буфер задач)
    ↓
Worker Pool (воркеры обрабатывают параллельно)
    ↓
Accounts → Cooldown → Available
```

**Гибридный подход:** Pool + Queue + Workers для контролируемой нагрузки и масштабируемости.

---

## 💡 Экономика

### LIMIT режим (по умолчанию)
- Комиссия: **~0%** (Maker)
- Скорость: ~100s на позицию
- Минимальные затраты при больших объемах

### MARKET режим (быстрый фарм)
- Комиссия: **~0.05%** (Taker)
- Скорость: ~2s на позицию
- Быстрее в **50-100 раз**

---

## 🔒 Безопасность

- ✅ Приватные ключи хранятся локально (не в коде)
- ✅ SQLite БД с credentials защищена на уровне ОС
- ✅ Прокси для анонимизации запросов
- ✅ Graceful Shutdown для безопасного завершения
- ✅ Автоматическое закрытие позиций при остановке

---

## ⚠️ Disclaimer

Этот софт предоставляется "как есть" для образовательных целей. Торговля криптовалютами связана с рисками. Используйте на свой страх и риск.

---

## 📄 Лицензия

MIT License

---

<p align="center">Сделано с ❤️ для Variational Protocol community</p>
