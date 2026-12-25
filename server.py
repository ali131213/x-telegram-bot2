"""Render Web Service entry point. Telegram wakes the service through HTTPS."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import signal
import sys
import time
from urllib.parse import urlsplit

import tornado.httpserver
import tornado.web
from telegram.error import BadRequest, InvalidToken, RetryAfter, TelegramError

from storage import quick_update

from app import VERSION, build_application
from core import BotProblem, Settings

LOG = logging.getLogger("xbot")
STARTUP_GRACE = 3.5  # Render gives HTTP health checks five seconds.


def webhook_config(token: str) -> tuple[str, str]:
    public_url = (os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_URL") or "").strip().rstrip("/")
    parsed = urlsplit(public_url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in ("", "/webhook")):
        raise BotProblem("Revisa RENDER_EXTERNAL_URL o PUBLIC_URL; debe ser la dirección HTTPS base del servicio.")
    if parsed.path == "/webhook":
        public_url = public_url[:-len("/webhook")]
    secret = os.getenv("WEBHOOK_SECRET", "").strip() or hashlib.sha256(
        ("xbot-webhook:" + token).encode()
    ).hexdigest()
    if not re.fullmatch(r"[A-Za-z0-9_-]{24,256}", secret):
        raise BotProblem("WEBHOOK_SECRET debe tener de 24 a 256 letras, números, guiones o guiones bajos.")
    return public_url, secret


async def wait_for_boot(state):
    """Allow a brief cold start, without ever claiming readiness on timeout."""
    boot = state.get("boot")
    if not state["ready"] and boot is not None and not boot.is_set():
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(STARTUP_GRACE):
                await boot.wait()


class Health(tornado.web.RequestHandler):
    def initialize(self, state):
        self.state = state

    def report(self):
        service = self.state.get("service")
        ready = self.state["ready"]
        workers = service is None or service.workers_ok()
        database = service is None or service.store.healthy
        # A foreign webhook is reported explicitly. Do not trigger a restart loop
        # which could race a different deployment for the same token.
        registered = self.state.get("registered", ready)
        # A Telegram outage should be visible without restarting a healthy
        # receiver and losing SQLite data every time the API is unreachable.
        webhook = (registered and not self.state.get("conflict", False)
                   and not self.state.get("unverified", False)
                   and not self.state.get("backlog", False))
        ok = bool(ready and workers and database and webhook)
        self.set_header("Cache-Control", "no-store")
        self.set_status(200 if ready and workers and database and registered else 503)
        return {"ok": ok, "service": "x-telegram-bot", "version": VERSION,
                "workers": workers, "storage": database, "webhook": webhook,
                "telegram": self.state.get("diagnostic", "starting" if not ready else "ok")}

    async def get(self):
        await wait_for_boot(self.state)
        self.write(self.report())

    async def head(self):
        await wait_for_boot(self.state)
        self.report()
        self.finish()


class Webhook(tornado.web.RequestHandler):
    def initialize(self, bot_app, secret, state):
        self.bot_app, self.secret, self.state = bot_app, secret, state

    async def post(self):
        supplied = self.request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not supplied.isascii() or not hmac.compare_digest(supplied, self.secret):
            self.set_status(403)
            self.finish({"ok": False})
            return
        await wait_for_boot(self.state)
        if not self.state["ready"]:
            self.set_status(503)
            self.finish({"ok": False})
            return
        try:
            data = json.loads(self.request.body)
            if not isinstance(data, dict) or type(data.get("update_id")) is not int:
                raise ValueError
            # Decode the Telegram object only in the worker. A new type of
            # message that this client can't parse mustn't block all delivery.
            control = quick_update(data)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
            self.set_status(400)
            self.finish({"ok": False})
            return
        service = self.bot_app.bot_data["service"]
        try:
            # Acknowledge only after saving the incoming update. On a DB error
            # Telegram receives 503 and can retry rather than losing the request.
            inserted = service.store.accept_update(data["update_id"], data)
        except Exception as exc:
            LOG.error("No se confirmó recepción: %s", type(exc).__name__)
            self.set_status(503)
            self.finish({"ok": False})
            return
        if control:
            service.control_wakeup.set()
        else:
            service.inbox_wakeup.set()
        if inserted:
            self.state["received"] = time.monotonic()
            LOG.info("Telegram: entrada guardada (%s).", "control" if control else "normal")
        self.write({"ok": True})


def make_web_app(bot_app, secret: str, state: dict):
    return tornado.web.Application([
        (r"/", Health, {"state": state}),
        (r"/health", Health, {"state": state}),
        (r"/webhook", Webhook, {"bot_app": bot_app, "secret": secret, "state": state}),
    ])


ALLOWED_UPDATES = ["message", "edited_message", "channel_post", "my_chat_member", "callback_query"]


async def register(bot, endpoint, secret):
    for attempt in range(4):
        try:
            async with asyncio.timeout(15):
                accepted = await bot.set_webhook(
                    url=endpoint, secret_token=secret, allowed_updates=ALLOWED_UPDATES,
                    max_connections=1, drop_pending_updates=False,
                )
            if not accepted:
                raise TelegramError("Webhook not confirmed")
            return
        except (BadRequest, InvalidToken):
            raise
        except (TelegramError, TimeoutError) as exc:
            if attempt == 3:
                raise
            delay = 2 ** attempt
            if isinstance(exc, RetryAfter):
                value = exc.retry_after
                delay = float(value.total_seconds() if hasattr(value, "total_seconds") else value) + 1
            LOG.warning("Registro del webhook aplazado: %s", type(exc).__name__)
            await asyncio.sleep(delay)


def delivery_error(message):
    # Never publish arbitrary Telegram error text, private IPs or URLs.
    if not message:
        return ""
    match = re.search(r"\b([345]\d{2})\b", message)
    if match:
        return "HTTP_" + match[1]
    lower = message.lower()
    if "timeout" in lower or "timed out" in lower:
        return "TIEMPO"
    if any(item in lower for item in ("ssl", "certificate", "tls")):
        return "TLS"
    if "connect" in lower or "resolve" in lower:
        return "CONEXION"
    return "OTRO"


async def inspect_webhook(bot, service, state, endpoint, secret):
    try:
        async with asyncio.timeout(12):
            info = await bot.get_webhook_info()
    except Exception:
        state.update(unverified=True, diagnostic="unverified")
        service.webhook_pending = None
        service.webhook_state = "no se pudo consultar"
        raise
    service.webhook_pending = info.pending_update_count
    reason = delivery_error(getattr(info, "last_error_message", None))
    when = getattr(info, "last_error_date", None)
    service.webhook_error = reason + (when.strftime(" · %d/%m %H:%M UTC") if reason and when else "")
    state.update(unverified=False, backlog=False)
    if not info.url:
        LOG.warning("Telegram no tiene webhook. Se vuelve a registrar sin descartar mensajes.")
        state.update(registered=False, diagnostic="missing")
        service.webhook_state = "sin registrar"
        await register(bot, endpoint, secret)
        state.pop("conflict", None)
        service.webhook_state = "restablecido"
        state.update(registered=True, diagnostic="ok")
    elif info.url != endpoint:
        # A second service may own the same token. Never alternate registrations.
        service.webhook_state = "otra dirección; revisa servicios duplicados"
        state.update(conflict=True, diagnostic="conflict")
        LOG.error("Webhook en otra dirección: revisa si otro servicio usa BOT_TOKEN.")
    else:
        service.webhook_state = "registrado"
        state.update(registered=True, diagnostic="ok")
        state.pop("conflict", None)
        # A historical error alone is not a current failure. Check whether
        # deliveries actually made progress since the previous observation.
        if not info.pending_update_count:
            state.pop("pending_since", None)
            return
        now = time.monotonic()
        first = "pending_since" not in state
        since = max(state.setdefault("pending_since", now), state.get("received", 0))
        if now - since >= 25:
            state.update(backlog=True, diagnostic="stalled")
            service.webhook_state = "registrado, entregas detenidas"
            LOG.warning("Telegram: entregas detenidas (%d); último error: %s.",
                        info.pending_update_count, reason or "sin datos")
            # Repair a stale secret or delivery route only for our exact URL.
            # The next inspection, not setWebhook, confirms queue recovery.
            if (now - since >= 55 and now >= state.get("repair_after", 0)
                    and when and 0 <= time.time() - when.timestamp() < 300
                    and reason in ("HTTP_401", "HTTP_403", "HTTP_404", "HTTP_502",
                                   "HTTP_503", "HTTP_504", "TIEMPO", "CONEXION")
                    and service.workers_ok() and service.store.healthy):
                state["repair_after"] = now + 900
                LOG.warning("Renovando el webhook actual sin descartar mensajes.")
                await register(bot, endpoint, secret)
        else:
            state["diagnostic"] = "pending"
        if reason and first:
            LOG.info("Telegram: %d pendiente(s); último error: %s.", info.pending_update_count, reason)


async def monitor_webhook(bot, service, state, endpoint, secret):
    while True:
        try:
            await inspect_webhook(bot, service, state, endpoint, secret)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning("Revisión del webhook: %s", type(exc).__name__)
        await asyncio.sleep(30 if service.webhook_pending or state.get("unverified") else 90)


async def serve():
    cfg = Settings.load()
    # A single download at a time fits a small free instance better.
    cfg.max_download_bytes = 250_000_000
    cfg.request_timeout = 600
    public_url, secret = webhook_config(cfg.token)
    try:
        bot_app = build_application(cfg, polling=False)
    except Exception as exc:
        LOG.error("No se pudo preparar la base o la aplicación (%s). Revisa DATABASE_URL y la disponibilidad de la base.",
                  type(exc).__name__)
        raise
    service = bot_app.bot_data["service"]
    state = {"ready": False, "registered": False, "service": service, "boot": asyncio.Event()}
    server = tornado.httpserver.HTTPServer(
        make_web_app(bot_app, secret, state), max_body_size=1_048_576,
        max_buffer_size=2_097_152, xheaders=True,
    )
    server.listen(int(os.getenv("PORT", "10000")), address="0.0.0.0")
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stopped.set)
    started = False
    try:
        async with bot_app:
            try:
                await service.startup(bot_app)
                await bot_app.start()
                started = True
                endpoint = public_url + "/webhook"
                await register(bot_app.bot, endpoint, secret)
                state.update(ready=True, registered=True)
                state["boot"].set()
                service.webhook_state = "registrado"
                service.tasks.append(asyncio.create_task(
                    monitor_webhook(bot_app.bot, service, state, endpoint, secret), name="supervision-webhook",
                ))
                LOG.info("X v%s · Webhook activo · /health · almacenamiento: %s.",
                         VERSION, "PostgreSQL" if service.store.persistent else "SQLite")
                await stopped.wait()
            finally:
                state["ready"] = False
                state["boot"].set()
                server.stop()
                if started:
                    await bot_app.stop()
                await service.shutdown(bot_app)
    finally:
        state["boot"].set()
        server.stop()
    # Leave the webhook registered: the next Telegram request must be able to wake Render.


def main() -> int:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.CRITICAL)
    logging.getLogger("httpcore").setLevel(logging.CRITICAL)
    logging.getLogger("telegram").setLevel(logging.CRITICAL)
    logging.getLogger("tornado.access").setLevel(logging.WARNING)
    try:
        asyncio.run(serve())
        return 0
    except InvalidToken:
        LOG.error("Telegram rechazó BOT_TOKEN. Comprueba que pertenece al bot de X.")
    except BotProblem as exc:
        LOG.error("%s", exc)
    except Exception as exc:
        LOG.error("No se pudo iniciar el webhook: %s. Revisa el token, la URL y la conexión.", type(exc).__name__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
