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
from urllib.parse import urlsplit

import tornado.httpserver
import tornado.web
from telegram import Update
from telegram.error import BadRequest, InvalidToken, RetryAfter, TelegramError

from storage import quick_update

from app import VERSION, build_application
from core import BotProblem, Settings

LOG = logging.getLogger("xbot")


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
        webhook = registered and not self.state.get("conflict", False)
        ok = bool(ready and workers and database and webhook)
        self.set_header("Cache-Control", "no-store")
        self.set_status(200 if ready and workers and database and registered else 503)
        return {"ok": ok, "service": "x-telegram-bot", "version": VERSION,
                "workers": workers, "storage": database, "webhook": webhook}

    def get(self):
        self.write(self.report())

    def head(self):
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
        if not self.state["ready"]:
            self.set_status(503)
            self.finish({"ok": False})
            return
        try:
            data = json.loads(self.request.body)
            if not isinstance(data, dict) or type(data.get("update_id")) is not int:
                raise ValueError
            update = Update.de_json(data, self.bot_app.bot)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
            self.set_status(400)
            self.finish({"ok": False})
            return
        store = self.bot_app.bot_data["service"].store
        try:
            # Acknowledge only after saving the incoming update. On a DB error
            # Telegram receives 503 and can retry rather than losing the request.
            store.accept_update(update.update_id, data)
        except Exception as exc:
            LOG.error("No se confirmó recepción: %s", type(exc).__name__)
            self.set_status(503)
            self.finish({"ok": False})
            return
        service = self.bot_app.bot_data["service"]
        if quick_update(data):
            service.control_wakeup.set()
        else:
            service.inbox_wakeup.set()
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


async def inspect_webhook(bot, service, state, endpoint, secret):
    async with asyncio.timeout(12):
        info = await bot.get_webhook_info()
    service.webhook_pending = info.pending_update_count
    if not info.url:
        LOG.warning("Telegram no tiene webhook. Se vuelve a registrar sin descartar mensajes.")
        state["registered"] = False
        await register(bot, endpoint, secret)
        state.pop("conflict", None)
        service.webhook_state = "restablecido"
        state["registered"] = True
    elif info.url != endpoint:
        # A second service may own the same token. Never alternate registrations.
        service.webhook_state = "otra dirección; revisa servicios duplicados"
        state["conflict"] = True
        LOG.error("Webhook en otra dirección: revisa si otro servicio usa BOT_TOKEN.")
    else:
        service.webhook_state = "registrado"
        state["registered"] = True
        state.pop("conflict", None)
        if info.pending_update_count and info.last_error_message:
            LOG.warning("Telegram informa entregas pendientes: %d; revisar /health y Logs.",
                        info.pending_update_count)


async def monitor_webhook(bot, service, state, endpoint, secret):
    while True:
        try:
            await inspect_webhook(bot, service, state, endpoint, secret)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            service.webhook_state = "no se pudo consultar"
            LOG.warning("Revisión del webhook: %s", type(exc).__name__)
        await asyncio.sleep(180)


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
    state = {"ready": False, "registered": False, "service": service}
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
                service.webhook_state = "registrado"
                service.tasks.append(asyncio.create_task(
                    monitor_webhook(bot_app.bot, service, state, endpoint, secret), name="supervision-webhook",
                ))
                LOG.info("X v%s · Webhook activo · /health · almacenamiento: %s.",
                         VERSION, "PostgreSQL" if service.store.persistent else "SQLite")
                await stopped.wait()
            finally:
                state["ready"] = False
                server.stop()
                if started:
                    await bot_app.stop()
                await service.shutdown(bot_app)
    finally:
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
