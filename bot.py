from __future__ import annotations
import asyncio
import html
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional
import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
log = logging.getLogger("sol-wallet")
CONFIG_DIR = Path.home() / ".local" / "share" / "opencode" / "drop" / "data"
CONFIG_PATH = CONFIG_DIR / "config.json"
STATE_PATH = CONFIG_DIR / "state.json"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_PROGRAM_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
WSOL_MINT = "So11111111111111111111111111111111111111112"
TOKEN_SYMBOLS = {USDT_MINT: "USDT", USDC_MINT: "USDC", WSOL_MINT: "wSOL"}
SCAN_LIMIT = 15
MAX_SIGS_KEPT = 250
DEFAULTS: dict[str, Any] = {
    "bot_token": "ВСТАВЬ_ТОКЕН_ОТ_@BotFather",
    "wallet": "ВСТАВЬ_АДРЕС_СОЛАНА_КОШЕЛЬКА",
    "rpc_url": "https://api.mainnet-beta.solana.com",
    "poll_interval_sec": 10,
    "rate_cache_sec": 300,
    "token_filter": [],
    "chats": [],
    "min_usd_notify": 0.01,
}
ENV_OVERRIDES = {
    "bot_token": "BOT_TOKEN",
    "wallet": "WALLET",
    "rpc_url": "RPC_URL",
    "poll_interval_sec": "POLL_INTERVAL_SEC",
    "chats": "CHATS",
    "min_usd_notify": "MIN_USD_NOTIFY",
}
def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception as e:
            log.error("Не удалось прочитать %s: %s", CONFIG_PATH, e)
    else:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        log.info("Создан новый конфиг: %s", CONFIG_PATH)
    for key, env_name in ENV_OVERRIDES.items():
        raw = os.environ.get(env_name)
        if not raw:
            continue
        if key == "chats":
            cfg[key] = [int(x) for x in raw.replace(" ", "").split(",") if x]
        elif key in ("poll_interval_sec", "min_usd_notify"):
            cfg[key] = float(raw) if key == "min_usd_notify" else int(raw)
        else:
            cfg[key] = raw
    return cfg
def load_state() -> dict[str, Any]:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception as e:
            log.error("Не удалось прочитать %s: %s", STATE_PATH, e)
    return {}
def save_state(state: dict[str, Any]) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(tmp, STATE_PATH)
class SolanaRPC:
    def __init__(self, session: aiohttp.ClientSession, url: str) -> None:
        self._session = session
        self._url = url
        self._id = 0
    async def call(self, method: str, params: list[Any]) -> Any:
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}
        last_err: Any = None
        for attempt in range(3):
            try:
                async with self._session.post(self._url, json=payload) as resp:
                    if resp.status == 429 or resp.status >= 500:
                        last_err = f"HTTP {resp.status}"
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                    data = await resp.json()
                    if "error" in data:
                        raise RuntimeError(f"RPC error: {data['error']}")
                    return data.get("result")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last_err = e
                await asyncio.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"RPC {method} не ответил после ретраев: {last_err}")
    async def signatures(self, wallet: str, limit: int = SCAN_LIMIT) -> list[dict]:
        res = await self.call(
            "getSignaturesForAddress", [wallet, {"limit": limit}]
        )
        return res or []
    async def transaction(self, sig: str) -> Optional[dict]:
        return await self.call(
            "getTransaction",
            [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
        )
    async def token_holdings(self, wallet: str) -> dict[str, tuple[float, int]]:
        holdings: dict[str, tuple[float, int]] = {}
        for program in (TOKEN_PROGRAM, TOKEN_PROGRAM_2022):
            res = await self.call(
                "getTokenAccountsByOwner",
                [wallet, {"programId": program}, {"encoding": "jsonParsed"}],
            )
            for acc in (res or {}).get("value", []):
                info = acc["account"]["data"]["parsed"]["info"]
                mint = info.get("mint")
                amt = info.get("tokenAmount") or {}
                amount = float(amt.get("uiAmount") or 0.0)
                if not mint or amount <= 0:
                    continue
                prev_amount, prev_dec = holdings.get(mint, (0.0, int(amt.get("decimals") or 0)))
                holdings[mint] = (prev_amount + amount, prev_dec)
        return holdings
    async def sol_balance(self, wallet: str) -> float:
        res = await self.call("getBalance", [wallet])
        return float((res or {}).get("value", 0)) / 1e9
class RateCache:
    SIMPLE_URL = "https://api.coingecko.com/api/v3/simple/price"
    CONTRACT_URL = "https://api.coingecko.com/api/v3/coins/solana/contract/{mint}"
    HEADERS = {"User-Agent": "sol-wallet-bot/1.0"}
    def __init__(self, session: aiohttp.ClientSession, ttl_sec: int) -> None:
        self._session = session
        self._ttl = ttl_sec
        self._cache: dict[str, tuple[Optional[float], float]] = {}
    async def _get(self, key: str, fetch) -> Optional[float]:
        now = time.time()
        if key in self._cache and now - self._cache[key][1] < self._ttl:
            return self._cache[key][0]
        try:
            value = await fetch()
        except Exception as e:
            log.debug("CoinGecko %s: %s", key, e)
            value = None
        self._cache[key] = (value, now)
        return value
    async def _simple(self, ids: str, vs: str) -> Optional[float]:
        async def fetch() -> Optional[float]:
            async with self._session.get(
                f"{self.SIMPLE_URL}?ids={ids}&vs_currencies={vs}", headers=self.HEADERS
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
                v = data.get(ids.split(",")[0], {}).get(vs)
                return float(v) if isinstance(v, (int, float)) and v > 0 else None
        return await self._get(f"{ids}:{vs}", fetch)
    async def usdt_huf(self) -> Optional[float]:
        return await self._simple("tether", "huf")
    async def sol_usd(self) -> Optional[float]:
        return await self._simple("solana", "usd")
    async def mint_usd(self, mint: str) -> Optional[float]:
        async def fetch() -> Optional[float]:
            async with self._session.get(
                self.CONTRACT_URL.format(mint=mint), headers=self.HEADERS
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
                v = (data.get("market_data") or {}).get("current_price", {}).get("usd")
                return float(v) if isinstance(v, (int, float)) else None
        return await self._get(f"mint:{mint}", fetch)
def short(addr: str) -> str:
    return addr if len(addr) <= 12 else f"{addr[:4]}…{addr[-4:]}"
def fmt_amount(value: float, decimals: int) -> str:
    d = max(0, min(int(decimals), 9))
    s = f"{value:.{d}f}"
    if d > 0 and "." in s:
        s = s.rstrip("0").rstrip(".")
    return s if s not in ("", "-") else "0"
def fmt_huf(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ") + " HUF"
def fmt_total(value: float) -> str:
    if value >= 1:
        return fmt_amount(value, 2)
    if value > 0:
        return fmt_amount(value, 4)
    return "0"
def parse_incoming(tx: Optional[dict], wallet: str) -> list[dict[str, Any]]:
    if not tx:
        return []
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return []
    slots: dict[int, dict[str, Any]] = {}
    for side in ("preTokenBalances", "postTokenBalances"):
        for e in meta.get(side) or []:
            idx = e.get("accountIndex")
            amount_info = e.get("uiTokenAmount") or {}
            decimals = amount_info.get("decimals")
            if decimals is None:
                decimals = e.get("uiTokenDecimals", 0)
            slot = slots.setdefault(
                idx,
                {
                    "mint": e.get("mint"),
                    "owner": e.get("owner"),
                    "decimals": int(decimals or 0),
                    "pre": 0.0,
                    "post": 0.0,
                },
            )
            slot["pre" if side.startswith("pre") else "post"] = float(
                (e.get("uiTokenAmount") or {}).get("uiAmount") or 0.0
            )
    agg: dict[str, dict[str, Any]] = {}
    for slot in slots.values():
        if slot["owner"] != wallet:
            continue
        delta = slot["post"] - slot["pre"]
        if delta <= 0:
            continue
        entry = agg.setdefault(
            slot["mint"],
            {"amount": 0.0, "decimals": int(slot["decimals"] or 0), "sender": None},
        )
        entry["amount"] += delta
        if entry["sender"] is None:
            for other in slots.values():
                if (
                    other["mint"] == slot["mint"]
                    and other["owner"]
                    and other["owner"] != wallet
                    and (other["post"] - other["pre"]) < 0
                ):
                    entry["sender"] = other["owner"]
                    break
    return [
        {"mint": mint, **entry} for mint, entry in agg.items()
    ]
def refresh_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔄 Обновить", callback_data="refresh")]]
    )
async def build_panel_text(rpc: SolanaRPC, wallet: str, rate_cache: RateCache) -> str:
    try:
        sol = await rpc.sol_balance(wallet)
        holdings = await rpc.token_holdings(wallet)
    except Exception as e:
        log.warning("Панель: не получить баланс: %s", e)
        return "⚠️ Ошибка RPC, попробуй ещё раз"
    total = holdings.get(USDT_MINT, (0.0, 6))[0]
    sol_usd = await rate_cache.sol_usd()
    if sol_usd is not None:
        total += sol * sol_usd
    for mint, (amount, _decimals) in holdings.items():
        if mint == USDT_MINT:
            continue
        price = await rate_cache.mint_usd(mint)
        if price is not None:
            total += amount * price
    text = f"💰 <b>{fmt_total(total)} USDT</b>"
    huf = await rate_cache.usdt_huf()
    if huf is not None:
        text += f" ≈ {fmt_huf(total * huf)}"
    return text
async def incoming_usd(inc: dict[str, Any], rate_cache: RateCache) -> Optional[float]:
    mint, amount = inc["mint"], inc["amount"]
    if mint in (USDT_MINT, USDC_MINT):
        return amount
    price = await rate_cache.mint_usd(mint)
    return None if price is None else amount * price
async def notify_incoming(
    bot: Bot,
    chats: list[int],
    incoming: list[dict[str, Any]],
    token_filter: list[str],
    rate_cache: RateCache,
    min_usd: float = 0.0,
) -> None:
    if not chats or not incoming:
        return
    lines: list[str] = []
    for inc in incoming:
        mint = inc["mint"]
        if token_filter and mint not in token_filter:
            continue
        if min_usd > 0:
            usd = await incoming_usd(inc, rate_cache)
            if usd is not None and usd < min_usd:
                log.info(
                    "Пропущена пыль: +%s %s (%.4f USD < %.2f)",
                    fmt_amount(inc["amount"], inc["decimals"]),
                    TOKEN_SYMBOLS.get(mint) or short(mint),
                    usd,
                    min_usd,
                )
                continue
        symbol = TOKEN_SYMBOLS.get(mint) or short(mint)
        lines.append(f"+{fmt_amount(inc['amount'], inc['decimals'])} {html.escape(symbol)}")
    if not lines:
        return
    text = "\n".join(lines)
    log.info("Уведомление: %s", text.replace("\n", " | "))
    for chat_id in chats:
        try:
            await bot.send_message(chat_id, text)
        except Exception as e:
            log.warning("Не отправилось в чат %s: %s", chat_id, e)
async def scanner(
    bot: Bot, rpc: SolanaRPC, rate_cache: RateCache, cfg: dict[str, Any], state: dict[str, Any]
) -> None:
    wallet = cfg["wallet"]
    interval = max(3, int(cfg.get("poll_interval_sec") or 10))
    log.info("Сканер запущен: кошелёк %s, интервал %d с", short(wallet), interval)
    while True:
        try:
            sigs = await rpc.signatures(wallet, SCAN_LIMIT)
            if not state.get("baseline_done"):
                state["processed"] = [s["signature"] for s in sigs]
                state["baseline_done"] = True
                save_state(state)
                log.info("База: %d существующих транзакций помечены как старые", len(sigs))
            else:
                processed = set(state.get("processed") or [])
                fresh = [
                    s for s in sigs
                    if s["signature"] not in processed and not s.get("err")
                ]
                fresh.sort(key=lambda s: s.get("blockTime") or 0)
                for s in fresh:
                    sig = s["signature"]
                    tx = await rpc.transaction(sig)
                    incoming = parse_incoming(tx, wallet)
                    if incoming:
                        await notify_incoming(
                            bot,
                            state.get("chats") or [],
                            incoming,
                            cfg.get("token_filter") or [],
                            rate_cache,
                            float(cfg.get("min_usd_notify") or 0),
                        )
                    processed.add(sig)
                    state["processed"] = list(processed)[-MAX_SIGS_KEPT:]
                    save_state(state)
        except Exception as e:
            log.warning("Сканирование: %s", e)
        await asyncio.sleep(interval)
def build_router(
    rpc: SolanaRPC, rate_cache: RateCache, cfg: dict[str, Any], state: dict[str, Any]
) -> Router:
    router = Router()
    wallet = cfg["wallet"]
    async def panel_text() -> str:
        return await build_panel_text(rpc, wallet, rate_cache)
    @router.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        chats = state.setdefault("chats", [])
        if message.chat.id not in chats:
            chats.append(message.chat.id)
            save_state(state)
        await message.answer(await panel_text(), reply_markup=refresh_kb())
    @router.message(Command("balance"))
    async def cmd_balance(message: Message) -> None:
        await message.answer(await panel_text(), reply_markup=refresh_kb())
    @router.callback_query(F.data == "refresh")
    async def cb_refresh(cb: CallbackQuery) -> None:
        try:
            await cb.answer("Обновляю…")
        except TelegramBadRequest as e:
            log.debug("Устаревший callback: %s", e)
        if not cb.message:
            return
        try:
            await cb.message.edit_text(await panel_text(), reply_markup=refresh_kb())
        except TelegramBadRequest as e:
            if "not modified" not in str(e).lower():
                log.warning("Обновление панели: %s", e)
        except Exception as e:
            log.warning("Обновление панели: %s", e)
    return router
async def start_health_server() -> None:
    port = int(os.environ.get("PORT") or 0)
    if not port:
        return
    from aiohttp import web
    async def ok(_request: "web.Request") -> "web.Response":
        return web.Response(text="ok")
    app = web.Application()
    app.router.add_get("/", ok)
    app.router.add_get("/healthz", ok)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Health-сервер слушает порт %d", port)
async def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    cfg = load_config()
    state = load_state()
    token = cfg["bot_token"]
    wallet = cfg["wallet"]
    if not token or token.startswith("ВСТАВЬ") or ":" not in token:
        print("Шаг 1: создай бота у @BotFather (/newbot) и вставь токен в")
        print(f"       {CONFIG_PATH}  →  поле \"bot_token\"")
        return
    if not wallet or wallet.startswith("ВСТАВЬ"):
        print(f"Шаг 2: укажи адрес Solana-кошелька в {CONFIG_PATH}  →  поле \"wallet\"")
        return
    if "api.mainnet-beta.solana.com" in cfg["rpc_url"]:
        log.warning(
            "Используется публичный RPC — для постоянной работы вставь в \"rpc_url\" "
            "бесплатный эндпоинт Helius/Alchemy."
        )
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
    rpc = SolanaRPC(session, cfg["rpc_url"])
    rate_cache = RateCache(session, int(cfg.get("rate_cache_sec") or 300))
    bot = Bot(token=token, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.include_router(build_router(rpc, rate_cache, cfg, state))
    if not state.get("chats") and cfg.get("chats"):
        state["chats"] = list(cfg["chats"])
        save_state(state)
    await start_health_server()
    scanner_task = asyncio.create_task(scanner(bot, rpc, rate_cache, cfg, state))
    log.info("Бот запущен, жду /start…")
    try:
        await dp.start_polling(bot)
    finally:
        scanner_task.cancel()
        await session.close()
if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("Остановлено.")
