# Solana Wallet Watcher → Telegram

Бот следит за Solana-кошельком:

- 💸 при **любом входящем SPL-переводе** (USDT, USDC, что угодно) шлёт уведомление в Telegram
  с суммой, отправителем и ссылкой на Solscan; для USDT ещё и эквивалент в HUF;
- 💰 команда `/start` показывает **панель баланса** (USDT и его пересчёт в HUF по курсу
  CoinGecko) с кнопкой **«🔄 Обновить»** — панель обновляется на месте;
- ⛽ на панели также баланс SOL (нужен для комиссий).

## Настройка (5 минут)

1. **Токен бота** — в Telegram у [@BotFather](https://t.me/BotFather):
   `/newbot` → скопируй токен вида `123456:AA...`.

2. **RPC-эндпоинт** — зарегистрируйся на [helius.dev](https://helius.dev) (бесплатно,
   1M кредитов/мес, хватит с большим запасом) и скопируй URL вида
   `https://mainnet.helius-rpc.com/?api-key=ВАШ_КЛЮЧ`.
   Альтернатива: [alchemy.com](https://alchemy.com) — 30M CU/мес.

3. **Конфиг** — открой `~/.local/share/opencode/drop/data/config.json` и заполни поля:

   | Поле | Что вписать |
   |---|---|
   | `bot_token` | токен от @BotFather |
   | `wallet` | адрес Solana-кошелька |
   | `rpc_url` | URL из Helius/Alchemy |
   | `poll_interval_sec` | частота опроса, сек (10 по умолчанию) |
   | `rate_cache_sec` | кэш курса USDT→HUF, сек (300) |
   | `min_usd_notify` | не уведомлять о переводах дешевле этой суммы в USD (0.01 = отсекать пыль, 0 = показывать всё) |
   | `token_filter` | пусто = уведомлять о любых токенах; список mint-адресов = только они |

4. **Запуск**:

   ```bash
   pip install -r requirements.txt
   python bot.py
   ```

5. В Telegram напиши боту `/start` — он запомнит чат и покажет панель.

## Файлы данных

- `~/.local/share/opencode/drop/data/config.json` — настройки (токен, кошелёк, RPC)
- `~/.local/share/opencode/drop/data/state.json` — обработанные транзакции и чаты уведомлений

Первый запуск помечает уже существующие транзакции как старые — уведомления придут
только за новые пополнения (за историю бот не спамит).

## Бесплатный хостинг без карты: Render + cron-job.org

Боту нужны только исходящие соединения, поэтому на бесплатном Render он живёт
как «web service», а не засыпает благодаря внешнему пингеру.

1. **GitHub**: создай аккаунт → New repository (public) → через веб-интерфейс
   загрузи `bot.py` и `requirements.txt` из этой папки.
2. **Render**: регистрация (без карты) → *New → Web Service* → подключи GitHub-репо:
   - Runtime: **Python 3**
   - Build: `pip install -r requirements.txt`
   - Start: `python bot.py`
   - Instance type: **Free**
3. **Переменные окружения** (Render → Environment):
   - `BOT_TOKEN` — токен бота
   - `WALLET` — адрес кошелька
   - `RPC_URL` — Helius/Alchemy URL (тот же, что в config.json)
   - `CHATS` — id чата для уведомлений (например `123456789`), чтобы
     уведомления не пропали после рестарта
4. **cron-job.org** (бесплатно, без карты): создай джобу, которая каждые 10 минут
   делает GET на `https://ТВОЙ-САЙТ.onrender.com/healthz`. Без этого Render
   засыпает через 15 минут без трафика (и просыпается ~минуту).

Диск у бесплатного Render эфемерный: после рестарта бот заново пометит
последние транзакции как старые (без спама) и возьмёт чат из `CHATS`.

Альтернативы без карты: Railway Free ($1/мес кредита — впритык, но ноль правок
кода), Hugging Face Spaces (2 vCPU, но код в открытом репо — токен только через
Secrets), свой комп/старый Android с Termux (бесплатно навсегда, пока включён).

## Автозапуск на сервере (systemd)

```ini
# /etc/systemd/system/sol-wallet.service
[Unit]
Description=Solana wallet Telegram watcher
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/opt/sol-wallet-bot
ExecStart=/usr/bin/python3 bot.py
Restart=always
RestartSec=5
User=ubuntu

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable --now sol-wallet
journalctl -u sol-wallet -f
```

Порты наружу открывать не нужно — бот сам ходит в Telegram и RPC.

## Нагрузка на лимиты RPC

Опрос раз в 10 сек ≈ 8 600 запросов/сутки ≈ 260 000/мес (+ запросы на разбор новых
транзакций). Это укладывается в бесплатный Helius (1M/мес) с запасом ×4 и в Alchemy
(30M CU) тем более. Если хочется экономнее — подними `poll_interval_sec` до 20–30.

## Нюансы

- **Спам-токены**: уведомления включают все входящие SPL-токены (в т.ч.airdrop-спам).
  Отфильтровать можно через `token_filter` (например, оставить только USDT).
- **HUF** считается только для USDT (курс CoinGecko, кэш 5 минут). Для других токенов
  показывается сумма в токенах.
- Публичный `api.mainnet-beta.solana.com` годится только для короткого теста — на
  постоянном сканировании он начнёт отдавать 429.
- Секреты лежат в `config.json` — поставь `chmod 600` на сервере.
