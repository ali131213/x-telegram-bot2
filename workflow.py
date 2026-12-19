"""Independent original-message archiving, X downloads and administrative actions."""
from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import time
from collections import defaultdict
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import urlsplit

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from core import BotProblem, HOSTS, Requester, URLS, alias_user_id, caption, chunks, extract_links, full_text
from formatting import identity

LOG = logging.getLogger("xbot")
TARGETS = {"usuario": "user", "galeria": "archive", "galería": "archive", "ambos": "both"}
ATTACHMENTS = (
    "photo", "video", "animation", "document", "audio", "voice", "video_note",
    "sticker", "contact", "location", "venue", "poll", "dice", "paid_media",
    "live_photo", "story", "game", "invoice", "giveaway", "giveaway_winners", "widget",
)


def seconds(error):
    value = error.retry_after
    return float(value.total_seconds() if hasattr(value, "total_seconds") else value) + 1


def has_x_intent(text):
    for match in URLS.finditer(text or ""):
        candidate = match.group().rstrip(".,;:!?)]}\"'")
        if not candidate.lower().startswith(("http://", "https://")):
            candidate = "https://" + candidate
        try:
            if urlsplit(candidate).hostname in HOSTS:
                return True
        except ValueError:
            pass
    return False


def pack_requester(person):
    return {
        "id": person.id, "name": person.name, "username": person.username,
        "requested_at": person.requested_at.isoformat(),
    }


def unpack_requester(data):
    return Requester(
        data["id"], data["name"], data.get("username"), datetime.fromisoformat(data["requested_at"]),
    )


async def wait_event(event, delay=None):
    if delay is None:
        await event.wait()
    else:
        try:
            await asyncio.wait_for(event.wait(), timeout=max(0.1, delay))
        except asyncio.TimeoutError:
            pass


class WorkflowMixin:
    def __init__(self, cfg):
        super().__init__(cfg)
        self.locks = defaultdict(asyncio.Lock)
        self.inbox_wakeup = asyncio.Event()
        self.control_wakeup = asyncio.Event()
        self.dispatch_failed = ContextVar("dispatch_failed", default=False)
        self.webhook_state = "sin comprobar"
        self.webhook_pending = None
        self.inbox_progress = {}

    def saved_job(self, record):
        payload = json.loads(record["payload"])
        return SimpleNamespace(
            chat_id=payload["chat_id"], status_message_id=payload["status_message_id"],
            url=record["source"], requester=unpack_requester(payload["requester"]), code=record["code"],
        )

    async def startup(self, app):
        # One damaged record must not prevent webhook registration.
        for record in self.store.interrupted_records():
            partial = bool(self.store.refs(record["code"], "user"))
            self.store.set_status(record["code"], "interrupted" if partial else "queued")
        for record in self.store.queued_records():
            try:
                job = self.saved_job(record)
            except (ValueError, TypeError, KeyError, AttributeError):
                self.store.set_status(record["code"], "interrupted")
                LOG.error("Descarga pendiente ilegible: %s", record["code"])
                continue
            self.users[job.requester.id] += 1
            self.queue.put_nowait(job)
        self.recover_originals()
        await super().startup(app)
        self.tasks.extend([
            asyncio.create_task(self.inbox_loop(app), name="recepcion"),
            asyncio.create_task(self.inbox_loop(app, control=True), name="control"),
        ])
        self.inbox_wakeup.set()
        self.control_wakeup.set()
        self.archive_wakeup.set()

    def recover_originals(self):
        if not self.cfg.archive_id:
            return
        # v1.3 kept undelivered hub messages directly in records.
        old = self.store.rows("""SELECT r.* FROM records r WHERE r.category='hub' AND r.status='new'
            AND r.retired_archive=0 AND NOT EXISTS (SELECT 1 FROM incoming_archives a WHERE a.code=r.code)""")
        for record in [*old, *self.store.waiting_originals()]:
            try:
                self.stage_hub(record)
            except (KeyError, ValueError, TypeError, AttributeError):
                LOG.error("Original ilegible, revisar código %s", record["code"])
        self.store.release_unbound(self.cfg.archive_id)
        self.archive_wakeup.set()

    async def error(self, update, context):
        # Each concurrent lane records its own failure without touching the other.
        self.dispatch_failed.set(True)
        await super().error(update, context)

    def workers_ok(self):
        return (all(not task.done() for task in self.tasks)
                and all(time.monotonic() - started < (45 if lane else 240)
                        for lane, started in self.inbox_progress.items()))

    async def inbox_loop(self, app, control=False):
        wakeup = self.control_wakeup if control else self.inbox_wakeup
        while True:
            wakeup.clear()
            try:
                row = self.store.inbox_next(control)
                if row is None:
                    await wait_event(wakeup, self.store.inbox_delay(control))
                    continue
                self.inbox_progress[control] = time.monotonic()
                self.dispatch_failed.set(False)
                try:
                    update = Update.de_json(json.loads(row["payload"]), app.bot)
                    if update is None:
                        raise ValueError("empty update")
                    # Download and archive workers run independently of dispatch.
                    async with asyncio.timeout(35 if control else 210):
                        await app.process_update(update)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOG.warning("Recepción aplazada (%s), intento %d", type(exc).__name__, row["attempts"] + 1)
                    self.dispatch_failed.set(True)
                if self.dispatch_failed.get():
                    self.store.inbox_retry(row["update_id"], row["attempts"])
                else:
                    self.store.inbox_done(row["update_id"])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.error("Almacenamiento de recepción pendiente: %s", type(exc).__name__)
                await asyncio.sleep(5)
            finally:
                self.inbox_progress.pop(control, None)

    def capture_original(self, update, *, command=False, edit=False):
        """Persist the literal message before validation, queue limits or any network I/O."""
        message, user = update.effective_message, update.effective_user
        if not message or not user or getattr(user, "is_bot", False):
            return None
        person = Requester(user.id, user.full_name, user.username,
                           (getattr(message, "edit_date", None) if edit else None)
                           or message.date or datetime.now(timezone.utc))
        self.store.observe_person(person.id, person.name, person.username)
        chat_id, source_id = message.chat_id, message.message_id
        text = message.text or message.caption or ""
        hidden = []
        for entity in (*(message.entities or ()), *(message.caption_entities or ())):
            url = getattr(entity, "url", None)
            if url and url not in hidden and url not in text:
                hidden.append(url)
        searchable = "\n".join([text, *hidden])
        attachment = next((k for k in ATTACHMENTS if getattr(message, k, None)), None)
        intent = not (command or edit or attachment) and has_x_intent(searchable)
        links = extract_links(searchable) if intent else []
        download = len(links) == 1
        kind = "comando" if command else attachment or ("enlace" if hidden or URLS.search(text) else "texto")
        if edit:
            kind = "edición de " + kind
        data = {"from_chat_id": chat_id, "message_id": source_id, "requester": pack_requester(person),
                "type": kind, "snapshot": searchable,
                "direct": bool(message.text and not attachment),
                "protected": bool(getattr(message, "has_protected_content", False))}
        category = "download" if download else "hub"
        key = f"{category}:{chat_id}:{source_id}"
        if edit:
            key = f"edit:{chat_id}:{source_id}:{update.update_id}"
        payload = {"chat_id": chat_id, "requester": data["requester"]} if download else {
            k: data[k] for k in ("from_chat_id", "message_id", "requester", "type")
        }
        record = self.store.create_record(key, person.id, links[0] if download else kind,
                                          category, payload, "new", original=data)
        self.stage_hub(record)
        return record, person, intent, links

    async def archive_command(self, update, context):
        self.capture_original(update, command=True)

    async def archive_edit(self, update, context):
        self.capture_original(update, edit=True)

    async def message(self, update, context):
        result = self.capture_original(update)
        if not result:
            return
        record, person, intent, links = result
        message = update.effective_message
        if not intent:
            return
        if len(links) != 1:
            await message.reply_text("Envía un enlace válido de una publicación de X/Twitter, uno por mensaje.")
            return
        if record["status"] != "new":
            return
        rejection = None
        if self.users[person.id] >= 2:
            rejection = "Ya tienes 2 solicitudes pendientes. Espera a que termine una."
        elif self.queue.qsize() >= 20:
            rejection = "La cola está llena. Inténtalo nuevamente cuando termine una descarga."
        if rejection:
            self.store.set_status(record["code"], "rejected")
            await message.reply_text(rejection)
            return
        payload = json.loads(record["payload"])
        try:
            status = await message.reply_text("Enlace recibido. Preparando descarga…")
        except (BadRequest, Forbidden) as exc:
            # The link has already been archived. A permanent refusal should not
            # leave a phantom active download or endlessly retry its receipt.
            self.store.set_status(record["code"], "failed")
            LOG.warning("No se pudo confirmar la solicitud %s: %s", record["code"], type(exc).__name__)
            return
        payload["status_message_id"] = status.message_id
        self.store.update_payload(record["code"], payload)
        self.store.set_status(record["code"], "queued")
        record["payload"] = json.dumps(payload)
        self.users[person.id] += 1
        self.queue.put_nowait(self.saved_job(record))

    def stage_hub(self, record):
        if not self.cfg.archive_id or record["retired_archive"]:
            return
        code = record["code"]
        incoming = self.store.one("SELECT state,payload FROM incoming_archives WHERE code=?", (code,))
        if incoming and incoming["state"] != "waiting":
            return
        data = json.loads((incoming or record)["payload"])
        person = unpack_requester(data["requester"])
        category = "Enlace de X recibido" if record["category"] == "download" else "Aportación: " + data["type"]
        header = identity(person, self.cfg, self.store.alias_for(person.id), code=code, category=category)
        dest = self.cfg.archive_id
        snapshot = data.get("snapshot", "")
        if data.get("direct") and snapshot and not data.get("protected"):
            # Literal text survives a deleted/edited original and preserves the URL
            # as supplied (including query parameters and hidden link targets).
            parts = chunks(header + "\n\n" + snapshot, 4000)
            if len(parts) > 1:
                parts = [header, *chunks(snapshot, 4096)]
            jobs = [{"chat_id": dest, "kind": "text", "body": html.escape(part),
                     "extra": {"_original": True}} for part in parts]
        else:
            jobs = [
                {"chat_id": dest, "kind": "text", "body": html.escape(header)},
                {"chat_id": dest, "kind": "copy", "extra": {
                    "_copy": {"from_chat_id": data["from_chat_id"], "message_id": data["message_id"]},
                    "_fallback": "" if data.get("protected") else snapshot,
                }},
            ]
        if incoming:
            self.store.stage_original(code, jobs)
        else:
            self.store.stage_jobs(code, jobs)
        self.archive_wakeup.set()

    def record_message(self, code, side, chat_id, message):
        date = getattr(message, "date", None)
        timestamp = date.timestamp() if isinstance(date, datetime) else time.time()
        self.store.add_ref(code, side, chat_id, message.message_id, timestamp)

    def archive(self, kind, file_id, body, extra=None, code=None):
        if self.cfg.archive_id or code:
            metadata = dict(extra or {})
            if code:
                metadata["_record"] = code
            self.store.enqueue(self.cfg.archive_id or 0, kind, file_id, body, metadata)
            self.archive_wakeup.set()

    async def deliver(self, app, job, post):
        finished = datetime.now(timezone.utc)
        code = getattr(job, "code", "")
        failed = list(post.get("warnings") or [])
        public_long = archive_long = False
        sent_count = 0
        total = len(post["media"])
        for index, media in enumerate(post["media"], 1):
            label = f"({index}/{total})"
            body, clipped = caption(post, label, self.cfg)
            public_long |= clipped
            try:
                sent, kind, file_id, extra = await self.upload(app, job.chat_id, media, body)
                if code:
                    self.record_message(code, "user", job.chat_id, sent)
                archive_body, clipped_archive = caption(
                    post, label, self.cfg, job.requester, finished,
                    requester_alias=self.store.alias_for(job.requester.id), code=code or None,
                )
                archive_long |= clipped_archive
                self.archive(kind, file_id, archive_body, extra, code=code)
                sent_count += 1
            except Forbidden:
                raise
            except TelegramError:
                failed.append(f"{label}: Telegram no confirmó el envío.")
            await asyncio.sleep(1.1)
        if not sent_count:
            raise BotProblem("No se pudo entregar ningún archivo. " + " ".join(failed))
        if public_long or archive_long:
            for text in full_text(post):
                if public_long:
                    try:
                        sent = await app.bot.send_message(job.chat_id, text, parse_mode=ParseMode.HTML)
                        if code:
                            self.record_message(code, "user", job.chat_id, sent)
                    except TelegramError:
                        failed.append("No se pudo entregar una parte del texto.")
                    await asyncio.sleep(1.1)
                if archive_long:
                    self.archive("text", None, text, code=code)
        if failed:
            self.archive("text", None, html.escape("Avisos:\n" + "\n".join(failed)), code=code)
        result = f"✅ Entregados: {sent_count} archivo(s)."
        if failed:
            result += "\n\n⚠️ " + "\n".join(failed)
        await self.edit_status(app, job, result[:3900])
        if code:
            self.store.add_ref(code, "user", job.chat_id, job.status_message_id)

    async def save_job_status(self, job, status):
        # A transient disconnect must not permanently kill the download worker.
        while True:
            try:
                if status == "failed":
                    self.store.add_ref(job.code, "user", job.chat_id, job.status_message_id,
                                       job.requester.requested_at.timestamp())
                self.store.set_status(job.code, status)
                return
            except Exception as exc:
                LOG.error("No se pudo guardar el estado de descarga: %s. Reintentando.", type(exc).__name__)
                await asyncio.sleep(5)

    async def download_loop(self, app):
        while True:
            job = await self.queue.get()
            self.active = True
            try:
                await self.save_job_status(job, "processing")
                await self.edit_status(app, job, "Descargando y preparando los archivos…")
                with TemporaryDirectory(prefix="xbot_") as temporary:
                    post = await self.run_downloader(job, Path(temporary))
                    await self.edit_status(app, job, "Descarga lista. Enviando a Telegram…")
                    await self.deliver(app, job, post)
                await self.save_job_status(job, "done")
            except BotProblem as exc:
                await self.save_job_status(job, "failed")
                await self.edit_status(app, job, "No se completó la descarga.\n\n" + str(exc))
            except asyncio.TimeoutError:
                await self.save_job_status(job, "failed")
                await self.edit_status(app, job, "La descarga tardó demasiado. Puedes reenviar el enlace.")
            except Forbidden:
                await self.save_job_status(job, "failed")
                LOG.warning("El solicitante no admite mensajes del bot.")
            except asyncio.CancelledError:
                # The persisted processing state decides safe recovery at the next startup.
                raise
            except Exception as exc:
                await self.save_job_status(job, "failed")
                LOG.error("Descarga fallida: %s", type(exc).__name__)
                await self.edit_status(app, job, "No se pudo procesar el enlace. Inténtalo otra vez.")
            finally:
                self.users[job.requester.id] -= 1
                if not self.users[job.requester.id]:
                    del self.users[job.requester.id]
                self.active = False
                self.queue.task_done()

    async def send_archive_job(self, app, job):
        metadata = json.loads(job["extra"])
        code = metadata.pop("_record", None)
        copying = metadata.pop("_copy", None)
        original = metadata.pop("_original", False)
        metadata = {key: value for key, value in metadata.items() if not key.startswith("_")}
        kind = job["kind"]
        if kind == "copy":
            args = dict(
                chat_id=job["chat_id"], from_chat_id=copying["from_chat_id"],
                message_id=copying["message_id"], disable_notification=True,
            )
            if code:
                references = self.store.refs(code, "archive")
                if references:
                    args["reply_parameters"] = ReplyParameters(
                        message_id=references[0]["message_id"], allow_sending_without_reply=True,
                    )
            copied = await app.bot.copy_message(**args)
            if code:
                self.store.add_ref(code, "archive", job["chat_id"], copied.message_id)
            return
        base = {
            "chat_id": job["chat_id"], "caption": job["body"], "parse_mode": ParseMode.HTML,
            "disable_notification": True,
        }
        if kind == "text":
            sent = await app.bot.send_message(
                job["chat_id"], job["body"], parse_mode=ParseMode.HTML, disable_notification=True,
                **({"disable_web_page_preview": True} if original else {}),
            )
        elif kind == "video":
            sent = await app.bot.send_video(
                video=job["file_id"], supports_streaming=True, **metadata, **base,
            )
        elif kind == "photo":
            sent = await app.bot.send_photo(photo=job["file_id"], **base)
        else:
            sent = await app.bot.send_document(document=job["file_id"], **base)
        if code:
            self.record_message(code, "archive", job["chat_id"], sent)

    async def archive_loop(self, app):
        while True:
            self.archive_wakeup.clear()
            try:
                job = self.store.next_job()
                if job is None:
                    await wait_event(self.archive_wakeup, self.store.archive_delay())
                    continue
                try:
                    code = json.loads(job["extra"]).get("_record", "")
                except (ValueError, TypeError, AttributeError):
                    self.store.write("UPDATE outbox SET attempts=12,extra=? WHERE id=?",
                                     (json.dumps({"_last_error": "Registro de archivo ilegible"}), job["id"]))
                    LOG.error("Copia apartada: metadatos ilegibles")
                    continue
                async with self.locks[code]:
                    record = self.store.record(code) if code else None
                    if record and record["retired_archive"]:
                        self.store.done(job["id"])
                        continue
                    try:
                        await self.send_archive_job(app, job)
                    except RetryAfter as exc:
                        self.store.retry(job["id"], seconds(exc))
                    except (BadRequest, Forbidden) as exc:
                        # Unsupported/protected/deleted sources and invalid permissions need admin review.
                        details = json.loads(job["extra"])
                        details["_last_error"] = str(exc)[:400]
                        self.store.archive_error(job, details, fallback=isinstance(exc, BadRequest))
                        LOG.warning("Archivo requiere revisión (%s): %s", code, type(exc).__name__)
                    except TelegramError:
                        self.store.retry(job["id"], min(3600, 30 * 2**min(job["attempts"], 7)))
                    except (KeyError, ValueError, TypeError, AttributeError) as exc:
                        details = json.loads(job["extra"])
                        details["_last_error"] = "No se pudo preparar esta copia: " + type(exc).__name__
                        self.store.archive_error(job, details, fallback=False)
                    else:
                        self.store.done(job["id"])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.error("Archivo pendiente: %s", type(exc).__name__)
                await asyncio.sleep(10)
            await asyncio.sleep(3.1)

    async def admin_records(self, update, context):
        if not self.is_owner(update):
            await update.effective_message.reply_text("Comando no disponible.")
            return
        try:
            uid = alias_user_id(context.args[0]) if context.args else None
        except BotProblem as exc:
            await update.effective_message.reply_text(str(exc))
            return
        lines = ["Registros recientes:"]
        for row in self.store.records(uid):
            alias = self.store.alias_for(row["user_id"]) or "NO ENLISTADO"
            lines.append(f"{row['code']} · {alias} · {row['user_id']} · {row['category']} · {row['status']}")
        for text in chunks("\n".join(lines)):
            await update.effective_message.reply_text(text)

    async def admin_unlisted(self, update, context):
        if not self.is_owner(update):
            await update.effective_message.reply_text("Comando no disponible.")
            return
        lines = ["Solicitantes no enlistados:"]
        for row in self.store.unlisted_people():
            lines.append(f"{row['user_id']} · {row['name']} · @{row['username']}" if row["username"]
                         else f"{row['user_id']} · {row['name']} · sin @usuario")
        for text in chunks("\n".join(lines)):
            await update.effective_message.reply_text(text)

    async def admin_pending(self, update, context):
        if not self.is_owner(update):
            await update.effective_message.reply_text("Comando no disponible.")
            return
        lines = [f"Copias pendientes: {self.store.pending()}", "Fallos que requieren revisión:"]
        for job in self.store.archive_failures():
            details = json.loads(job["extra"])
            code = details.get("_record", "anterior")
            reason = details.get("_last_error", "Fallo temporal repetido")[:120]
            lines.append(f"{code} · cola {job['id']} · tipo {job['kind']}\n{reason}")
        counts = self.store.inbox_counts()
        lines.append(f"Recepciones agotadas: {counts.get('failed', 0)}")
        waiting = self.store.waiting_originals()[:20]
        if waiting:
            lines.append("Originales esperando canal o revisión: " + ", ".join(row["code"] for row in waiting))
        for text in chunks("\n".join(lines)):
            await update.effective_message.reply_text(text)

    async def admin_retry(self, update, context):
        if not self.is_owner(update):
            await update.effective_message.reply_text("Comando no disponible.")
            return
        self.recover_originals()
        self.store.retry_archives()
        self.archive_wakeup.set()
        await update.effective_message.reply_text("Se reintentará la cola de archivo.")

    async def withdraw(self, update, context):
        if not self.is_owner(update):
            await update.effective_message.reply_text("Comando no disponible.")
            return
        if not context.args:
            await update.effective_message.reply_text(
                "Usa /retirar CODIGO [usuario|galeria|ambos]. Obtén el código en la galería o con /registros."
            )
            return
        code = context.args[0].upper()
        if not self.store.record(code):
            await update.effective_message.reply_text("No existe un registro con ese código.")
            return
        if len(context.args) > 1:
            target = TARGETS.get(context.args[1].lower())
            if not target:
                await update.effective_message.reply_text("Elige usuario, galeria o ambos.")
                return
            await self.withdraw_preview(update.effective_message, code, target)
            return
        await update.effective_message.reply_text(
            f"¿Qué quieres retirar de {code}?",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("Del usuario", callback_data=f"rt_select:{code}:user"),
                 InlineKeyboardButton("De la galería", callback_data=f"rt_select:{code}:archive")],
                [InlineKeyboardButton("De ambos", callback_data=f"rt_select:{code}:both")],
            ]),
        )

    async def withdraw_preview(self, message, code, target):
        record = self.store.record(code)
        if not record:
            await message.reply_text("Registro no encontrado.")
            return
        if record["status"] in ("new", "queued", "processing") and record["category"] == "download":
            await message.reply_text("La descarga todavía está en curso. Espera a que termine antes de retirarla.")
            return
        refs = self.store.refs(code, target)
        eligible = sum(time.time() - ref["sent_at"] < 172800 for ref in refs)
        token = self.store.confirmation(code, target)
        await message.reply_text(
            f"Retiro {code} · destino: {target}\n"
            f"Mensajes registrados: {len(refs)}; dentro de 48 horas: {eligible}.\n"
            "La eliminación es definitiva. No elimina archivos guardados ni reenvíos a otros chats. "
            "Si incluyes la galería, se cancelarán sus copias todavía pendientes.\n\n¿Confirmas?",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Confirmar retiro", callback_data=f"rt_go:{token}"),
                InlineKeyboardButton("Cancelar", callback_data=f"rt_cancel:{token}"),
            ]]),
        )

    async def withdrawal_callback(self, update, context):
        query = update.callback_query
        chat = update.effective_chat
        if not self.is_owner(update) or not chat or chat.type != ChatType.PRIVATE or chat.id != self.cfg.owner_id:
            await query.answer("Comando no disponible.", show_alert=True)
            return
        await query.answer()
        parts = (query.data or "").split(":")
        if len(parts) == 3 and parts[0] == "rt_select" and parts[2] in ("user", "archive", "both"):
            await self.withdraw_preview(query.message, parts[1], parts[2])
            return
        if len(parts) != 2 or parts[0] not in ("rt_go", "rt_cancel"):
            return
        confirmation = self.store.consume_confirmation(parts[1])
        if confirmation is None:
            await query.edit_message_text("Confirmación vencida o ya utilizada. Vuelve a usar /retirar.")
            return
        if parts[0] == "rt_cancel":
            await query.edit_message_text("Retiro cancelado.")
            return
        code, target = confirmation["code"], confirmation["target"]
        removed = missing = expired = failed = 0
        async with self.locks[code]:
            record = self.store.record(code)
            if not record or record["status"] in ("queued", "processing"):
                await query.edit_message_text("El registro está en proceso; no se realizó el retiro.")
                return
            self.store.retire(code, target)
            self.archive_wakeup.set()
            for ref in self.store.refs(code, target):
                if time.time() - ref["sent_at"] >= 172800:
                    expired += 1
                    continue
                try:
                    await context.bot.delete_message(chat_id=ref["chat_id"], message_id=ref["message_id"])
                except RetryAfter as exc:
                    await asyncio.sleep(seconds(exc))
                    try:
                        await context.bot.delete_message(chat_id=ref["chat_id"], message_id=ref["message_id"])
                    except TelegramError:
                        failed += 1
                        continue
                    self.store.mark_deleted(ref)
                    removed += 1
                except BadRequest as exc:
                    if "message to delete not found" in str(exc).lower():
                        self.store.mark_deleted(ref)
                        missing += 1
                    else:
                        failed += 1
                except TelegramError:
                    failed += 1
                else:
                    self.store.mark_deleted(ref)
                    removed += 1
                await asyncio.sleep(1.1)
        await query.edit_message_text(
            f"Retiro {code}\nEliminados: {removed}\nYa ausentes: {missing}\n"
            f"Fuera de plazo: {expired}\nFallidos: {failed}\n"
            "Los fallidos conservan su registro para poder revisarlos o reintentar."
        )
