"""Owner-initiated Telegram notices. Nothing here runs on a timer or on startup."""
from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatType
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from core import BotProblem, alias_user_id, clip, units

LOG = logging.getLogger("xbot")
ACTIVE = ("🟢 HotDeliveryBot está activo.\n\n"
          "Ya puedes enviarme enlaces de X/Twitter para descargar videos y fotos.")
# Small public MP4. Only /pruebax or confirmation of the default notice runs this.
CHECK_URL = "https://x.com/i/status/1790637656616943991"
ADMIN_ONLY = "Solo el administrador puede usar este comando en privado. Comprueba tu cuenta con /id."


@dataclass(frozen=True)
class Draft:
    token: str
    chat_id: int
    message_id: int
    body: str
    recipients: tuple[int, ...]
    expires: float


class Notices:
    def __init__(self, service):
        self.service = service
        self.draft: Draft | None = None
        self.task: asyncio.Task | None = None
        self.checking = False
        self.check_detail = ""

    async def shutdown(self):
        self.draft = None
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    def owner_chat(self, update):
        chat = update.effective_chat
        return (self.service.is_owner(update) and chat and chat.type == ChatType.PRIVATE
                and chat.id == self.service.cfg.owner_id)

    def recipients(self, bot):
        # Optional restoration for former users after loss of a temporary disk.
        saved = os.getenv("NOTICE_USER_IDS", "").strip()
        restored = [alias_user_id(item) for item in saved.split(",")] if saved else []
        return self.service.store.notice_recipients(self.service.cfg.owner_id, bot.id, restored)

    async def preview(self, update, context):
        message = update.message
        if not message or not self.owner_chat(update):
            if message:
                await message.reply_text(ADMIN_ONLY)
            return
        if self.task and not self.task.done():
            await message.reply_text("Ya hay un aviso en curso. Espera el resultado.")
            return
        self.draft = None
        words = message.text.split(maxsplit=1)
        body = words[1].strip() if len(words) == 2 else ACTIVE
        if units(body) > 3000:
            await message.reply_text("El aviso es demasiado largo. Acórtalo a 3,000 caracteres o menos.")
            return
        try:
            ids = self.recipients(context.bot)
        except BotProblem:
            await message.reply_text("Revisa NOTICE_USER_IDS en Render. Usa IDs positivos separados por comas.")
            return
        if not ids:
            await message.reply_text(
                "No hay otros chats registrados para el aviso. Pide que te escriban al bot o envíen /start. "
                "Si cambiaste de base, puedes restaurar los IDs de usuarios anteriores con NOTICE_USER_IDS."
            )
            return
        labels = self.service.store.all_aliases()
        names = ", ".join(f"{labels[uid]} ({uid})" if uid in labels else str(uid) for uid in ids)
        check = "Al confirmar probaré la descarga de un video de X.\n" if body == ACTIVE else ""
        token = secrets.token_hex(12)
        reply = await message.reply_text(
            f"Vista previa · {len(ids)} destinatario(s)\n{clip(names, 680)}\n\n"
            f"{check}Solo se enviará este texto:\n\n{body}\n\n"
            "Válido por 5 minutos. Solo tú ves esta vista previa.",
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(f"Enviar a {len(ids)}", callback_data=f"av_send:{token}"),
                InlineKeyboardButton("Cancelar", callback_data=f"av_cancel:{token}"),
            ]]),
        )
        self.draft = Draft(token, message.chat_id, reply.message_id, body, ids, time.monotonic() + 300)

    async def decide(self, update, context):
        query = update.callback_query
        if not self.owner_chat(update):
            await query.answer("Comando no disponible.", show_alert=True)
            return
        action, _, token = (query.data or "").partition(":")
        draft = self.draft
        if (not draft or action not in ("av_send", "av_cancel") or token != draft.token
                or not query.message or query.message.message_id != draft.message_id
                or draft.chat_id != update.effective_chat.id or time.monotonic() >= draft.expires):
            await query.answer("Vista previa vencida o ya utilizada. Usa /anunciar.", show_alert=True)
            return
        # Consume once, before yielding control. A replay, double tap or restart
        # cannot start (or resume) delivery. No notice goes through the outbox.
        self.draft = None
        if action == "av_cancel":
            await query.answer()
            await query.edit_message_text("Aviso cancelado. No se envió a nadie.")
            return
        await query.answer()
        progress = "Comprobando la descarga de X…" if draft.body == ACTIVE else "Enviando aviso…"
        await query.edit_message_text(progress)
        self.task = asyncio.create_task(self._run(context.bot, draft), name="aviso-manual")

    async def test_video(self, update, context):
        message = update.message
        if not message:
            return
        if not self.owner_chat(update):
            await message.reply_text(ADMIN_ONLY)
            return
        if self.checking:
            await message.reply_text("Ya hay una prueba de X en curso.")
            return
        progress = await message.reply_text("Probando la descarga de un video público de X…")
        ok = await self.check_download()
        title = "✅ Video de prueba descargado y verificado." if ok else "No se pudo verificar el video de prueba."
        result = f"{title}\n{self.check_detail}\nNo se envió ningún aviso."
        try:
            await progress.edit_text(result)
        except TelegramError:
            await message.reply_text(result)

    async def check_download(self):
        svc = self.service
        if self.checking or svc.active or not svc.queue.empty():
            self.check_detail = "Hay otra descarga o prueba en curso. Vuelve a intentarlo al terminar."
            return False
        if (not svc.workers_ok() or not svc.store.healthy
                or svc.webhook_state not in ("registrado", "restablecido", "sin comprobar")):
            self.check_detail = "El servicio no está listo. Revisa /estado."
            return False
        self.checking = True
        self.check_detail = "La respuesta no contiene un MP4 válido."
        try:
            async with asyncio.timeout(55):
                with TemporaryDirectory(prefix="xbot_check_") as tmp:
                    folder = Path(tmp)
                    result = await svc.run_downloader(SimpleNamespace(url=CHECK_URL), folder,
                                                      maximum=5_000_000)
                    for media in result["media"]:
                        path = Path(media["path"])
                        if (media["kind"] != "video" or not path.is_file()
                                or not 0 < path.stat().st_size <= 5_000_000
                                or any(media.get(key, 0) <= 0 for key in ("width", "height", "duration"))):
                            continue
                        with path.open("rb") as video:
                            head = video.read(12)
                        if head[4:8] == b"ftyp":
                            self.check_detail = (f"{media['width']} × {media['height']} · "
                                                 f"{media['duration']:.1f} s · {svc.last_download}")
                            return True
        except TimeoutError:
            self.check_detail = "Se agotó el tiempo de la prueba de X."
        except BotProblem as exc:
            self.check_detail = f"{exc}\nDiagnóstico: {svc.last_download}"
        except Exception as exc:
            self.check_detail = "Error al preparar la prueba. Consulta los registros de Render."
            LOG.warning("Prueba manual de descarga: %s", type(exc).__name__)
        finally:
            self.checking = False
        return False

    async def _run(self, bot, draft):
        try:
            if draft.body == ACTIVE and not await self.check_download():
                result = ("No se envió el aviso. No pude confirmar la descarga de un video de X.\n"
                          f"{self.check_detail}\nUsa /pruebax para comprobarlo sin enviar avisos.")
            else:
                result = await self._deliver(bot, draft)
        except Exception as exc:
            LOG.error("Envío manual interrumpido: %s", type(exc).__name__)
            result = "Envío interrumpido. Algunas copias pueden haberse enviado. No se repetirá automáticamente."
        try:
            await bot.edit_message_text(chat_id=draft.chat_id, message_id=draft.message_id, text=result)
        except TelegramError:
            try:
                await bot.send_message(chat_id=draft.chat_id, text=result)
            except TelegramError:
                LOG.warning("No se pudo entregar el informe del aviso al administrador.")

    async def _deliver(self, bot, draft):
        # Never add people who joined after the preview. A block can remove a recipient.
        allowed = set(self.recipients(bot))
        sent = blocked = errors = uncertain = 0
        for uid in draft.recipients:
            if uid not in allowed:
                continue
            for attempt in range(2):
                try:
                    async with asyncio.timeout(12):
                        await bot.send_message(chat_id=uid, text=draft.body, disable_web_page_preview=True)
                    sent += 1
                except RetryAfter as error:
                    # Only a definite rejection is safe to retry; no delayed scheduling.
                    delay = error.retry_after
                    delay = delay.total_seconds() if hasattr(delay, "total_seconds") else float(delay)
                    if attempt or delay > 10:
                        return self._report(draft, sent, blocked, errors, uncertain) + "\nLímite de Telegram."
                    await asyncio.sleep(delay + 1)
                    continue
                except Forbidden:
                    blocked += 1
                    self.service.store.notice_block(uid, True)
                except BadRequest:
                    errors += 1
                except (TelegramError, TimeoutError):
                    uncertain += 1
                break
            await asyncio.sleep(0.15)
        return self._report(draft, sent, blocked, errors, uncertain)

    @staticmethod
    def _report(draft, sent, blocked, errors, uncertain):
        skipped = len(draft.recipients) - sent - blocked - errors - uncertain
        return (f"Resultado del aviso · {len(draft.recipients)} destinatario(s)\n"
                f"Envíos aceptados por Telegram: {sent}\n"
                f"Sin acceso: {blocked} · Fallidos: {errors}\n"
                f"Sin confirmar: {uncertain} · Omitidos: {skipped}\n\n"
                "Telegram no confirma la lectura.")
