<div align="center">

# 🛡️ Telegramの风纪委员

**Бот для проверки участников и защиты от спама в Telegram-группах на основе поведения**

[![Telegram](https://img.shields.io/badge/Telegram-@Shirai__Kuroko__Bot-26A5E4?logo=telegram&logoColor=white)](https://t.me/Shirai_Kuroko_Bot)
[![Python](https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Kurigram](https://img.shields.io/badge/Kurigram-MTProto-26A5E4?logo=telegram&logoColor=white)](https://github.com/KurimuzonAkuma/kurigram)
[![Redis](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)](https://redis.io/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](docker-compose.yaml)
[![License](https://img.shields.io/github/license/z-mio/judgment-bot)](LICENSE)

[简体中文](README.md) · [English](README.en.md) · [日本語](README.ja.md) · **Русский**

</div>

---

> [!NOTE]
> Бот отвечает на китайском. Сообщение с проверкой двуязычное (китайский / английский).

## ✨ Возможности

- 🧩 **Проверка при входе**: три уровня — встроенная кнопка с эмодзи, встроенный Turnstile Mini App или внешний сервис поведенческого риск-контроля
- 💬 **Проверка комментариев**: мгновенная проверка комментаторов канала, не состоящих в группе, с глобальным доверием на 30 дней
- 🚨 **Анти-рейд**: тихое временное исключение при резких наплывах и усиленная проверка при медленной атаке
- 🔨 **Помощь участников**: участники со стажем ≥ 30 дней могут использовать `/kick` против новых спамеров с очисткой недавних сообщений
- 🧹 **Очистка чата**: автоудаление служебных сообщений, сообщений пользователей с 30-дневной меткой неудачи и вызовов гостевых ботов новичками

## 🏗️ Архитектура

Открытый бот отвечает за сессии, права и санкции, с опциональным подключением к официальному сервису риск-контроля (`verify.telekit.org`) и автоматическим откатом на встроенную кнопку при сбое.

```mermaid
flowchart LR
    TG["Telegram группы / комментарии"] <-->|MTProto| BOT["judgment-bot (Открытый исполнитель)"]
    BOT <--> REDIS[("Redis 7")]
    BOT -.->|По умолчанию / Откат| LOCAL["Кнопка эмодзи / Turnstile"]
    BOT <-->|Опционально| RISK["Официальный риск-сервис<br/>verify.telekit.org"]
```

## 📖 Команды

| Команда | Доступ | Описание |
| --- | --- | --- |
| `/kick` | Старожилы / Админы | Ответом на спам банит отправителя и чистит его сообщения среди последних 100; ответом на пост канала банит канал (только админы) |
| `/unban <@username \| ID>` | Админы | Разбанить пользователя и уведомить в ЛС |
| `/raid [on \| off]` | Админы | Показать статистику анти-рейда или переключить вручную |
| `/start` · `/help` | Все | Список команд |

<details>
<summary><b>Правила и ограничения</b></summary>

<br>

- **`/kick`**: инициатор в группе ≥ 30 дней, цель < 30 дней; перезарядка по стажу (≥ 90 дн: 1 мин / ≥ 60 дн: 30 мин / ≥ 30 дн: 1 ч); для админов без ограничений
- **Анти-рейд**: включается при ≥ 15 входах за 5 мин с долей прохождения ≤ 20% или ≥ 20 входах за 1 мин; отключается через ≥ 10 мин при < 5 входах за 5 мин
- **Медленная атака**: включает принудительный челлендж при ≥ 20 входах за 60 мин с прохождением ≤ 15%; снимается при < 5 входах за 30 мин
- **Комментарии**: лимит 30 с, удаление при тайм-ауте, бан после 5 неудач подряд в группе; участники группы и админы канала освобождены

</details>

## 🚀 Быстрый старт

1. Получите `BOT_TOKEN` у [@BotFather](https://t.me/BotFather), а `API_ID` и `API_HASH` на [my.telegram.org](https://my.telegram.org)
2. Назначьте бота администратором группы (**Блокировка пользователей**, **Удаление сообщений**; для распознавания админов канала добавьте бота и в связанный канал)
3. Настройте и запустите:

```shell
cp .env.example .env
docker compose up -d
```

<details>
<summary>Запуск из исходников (Python 3.12+ / uv / Redis)</summary>

<br>

```shell
uv sync
uv run bot.py
```

</details>

## ⚙️ Настройка

| Переменная | Описание | По умолчанию |
| --- | --- | --- |
| `API_ID` | Telegram API ID | **Обязательно** |
| `API_HASH` | Telegram API Hash | **Обязательно** |
| `BOT_TOKEN` | Токен от BotFather | **Обязательно** |

<details>
<summary><b>Дополнительные настройки (Прокси / Redis / Turnstile / Риск-сервис)</b></summary>

<br>

| Переменная | Описание | По умолчанию |
| --- | --- | --- |
| `BOT_PROXY` | Адрес прокси (поддерживается `PROXY`) | Пусто |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_PASSWORD` | Подключение Redis (подставляется в `docker compose`) | `localhost` / `6379` / Пусто |
| `DEBUG` | Отладочные логи (`true` / `false`) | `false` |
| `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY` | Вместе включают встроенный Mini App | Пусто |
| `TURNSTILE_HOSTNAME` | Проверка домена Turnstile | Пусто |
| `VERIFY_WEB_HOST` / `VERIFY_WEB_PORT` | Адрес/порт встроенного web и callback | `0.0.0.0` / `8080` |
| `RISK_API_URL` / `RISK_API_SECRET` | Официальный сервис (`https://verify.telekit.org`) и ключ | Пусто |
| `RISK_BOT_ID` / `RISK_KEY_VERSION` | Идентификатор инстанса и версия ключа | `judgment-bot` / `v1` |
| `RISK_MODE` | `off` / `shadow` / `challenge_only` / `enforce` | `off` |

- Для встроенного Turnstile проксируйте `VERIFY_WEB_PORT` по HTTPS и укажите домен Mini App в `@BotFather`
- Для официального риск-сервиса укажите `https://verify.telekit.org` в `RISK_API_URL` и в настройках Mini App `@BotFather`

</details>

## 📄 License

[MIT](LICENSE) © 梓澪
