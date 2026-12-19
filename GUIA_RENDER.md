# Instalación desde cero en Render — v1.5

Si ya tienes un bot, sigue ACTUALIZAR_v1_5.md: no necesitas crear otro bot ni otro servicio.

## 1. Bot y repositorio

1. En Telegram abre el BotFather oficial: https://t.me/BotFather. Usa /newbot y conserva el token como una contraseña.
2. Crea un repositorio en https://github.com/new; usa un repositorio privado porque el catálogo inicial contiene IDs y etiquetas de Telegram.
3. Descomprime el paquete. Sube el **contenido** de x_telegram_bot mediante Add file → Upload files y confirma con Commit changes.
4. Dockerfile, server.py, app.py, avisos.py, storage.py, workflow.py y requirements.txt deben quedar en la raíz del repositorio. No subas el ZIP sin descomprimir ni un .env con secretos.

Si reutilizas un token, evita que otro servicio antiguo siga cambiando su webhook. Usa una sola instancia de este bot.

## 2. Servicio en Render

1. En https://dashboard.render.com/ elige New → Web Service y conecta ese repositorio.
2. Rama: la que contiene los archivos, normalmente main.
3. Runtime: Docker. Root Directory: vacío. Dockerfile Path: ./Dockerfile.
4. Plan: Free. Health Check Path: /health.
5. En Environment añade BOT_TOKEN con el token real, TIMEZONE con America/Puerto_Rico y PHOTO_MODE con original.
6. Despliega y espera a que indique Live. El Dockerfile instala FFmpeg e inicia python server.py.
7. Abre la URL del servicio terminada en /health. Debe responder ok: true.

No elijas Background Worker ni cambies el arranque a python app.py. Render proporciona RENDER_EXTERNAL_URL automáticamente.

## 3. Administrador

1. En el chat privado del bot envía /id.
2. Copia tu ID numérico a OWNER_ID en Environment de Render. Para la cuenta indicada por ti es 1162006141; compruébalo con /id.
3. Guarda y aplica los cambios.

OWNER_ID no limita quién descarga. No configures ALLOWED_USER_IDS ni ACCESS_CHAT_ID.

## 4. Canal privado

1. Crea un canal privado y añade al bot como administrador con permiso de publicar.
2. Publica un mensaje nuevo en el canal mientras el bot está activo.
3. En privado con el bot usa /canales para consultar el ID, normalmente un número negativo que empieza por -100.
4. Usa /archivo seguido de ese ID. El comando comprueba el canal y envía una prueba.
5. Guarda también el número en ARCHIVE_CHAT_ID en Environment y aplica los cambios.

Reenviar un mensaje del canal al bot es ahora una aportación silenciosa; no se usa como asistente de configuración. Usa /canales y una publicación nueva en el canal.

## 5. Persistencia gratuita opcional

Sin DATABASE_URL funciona con SQLite. El disco de Render Free es temporal: puede perder registros, etiquetas nuevas y copias pendientes al reiniciar.

Para conservarlos, crea un proyecto Free en https://console.neon.tech/, abre Connect y copia la conexión PostgreSQL completa con sus parámetros SSL. Añádela a DATABASE_URL en Environment de Render, sin comillas ni la palabra psql. El bot crea las tablas automáticamente. No publiques esa conexión en GitHub.

Después del despliegue, /estado desde tu cuenta de administrador debe mostrar “Registro persistente: PostgreSQL”. No hace falta contratar una base de Render; su PostgreSQL gratuito tiene una duración limitada. Los planes gratuitos de Render y Neon tienen cuotas y pueden cambiar: comprueba las condiciones al registrarte.

La primera conexión a una base nueva no importa automáticamente el SQLite anterior. Si tenías etiquetas personalizadas, expórtalas y usa USER_ALIASES_JSON como explica ACTUALIZAR_v1_5.md.

## 6. Prueba de funcionamiento

1. /version debe mostrar v1.5.
2. /aliases debe incluir las cinco etiquetas iniciales, salvo tus modificaciones previas.
3. Envía un enlace público de X con un video corto: debe llegar con el texto del post y numeración compacta, sin enlace añadido.
4. Comprueba la galería: debe incluir la URL original y, por separado, la multimedia descargada con el mismo código.
5. Envía un texto o video sin enlace de descarga: el bot no responde; comprueba su copia en el canal.
6. Pide una descarga a otra cuenta: no necesita autorización por ID ni @usuario.
7. Consulta /registros y /nuevos desde tu cuenta de administrador.
8. Para probar el retiro usa un registro de prueba reciente: /retirar CODIGO. Selecciona destino y confirma. No uses contenido que quieras conservar.
9. Prueba /anunciar desde tu cuenta y pulsa Cancelar. La instalación no manda un aviso a los usuarios.

Consulta ACTUALIZAR_v1_5.md para los avisos y las secciones 5 y 6 de ACTUALIZAR_v1_4.md para la guía de archivo y retiros.

## Problemas habituales

| Problema | Qué revisar |
| --- | --- |
| /start tarda | Render Free puede estar despertando; espera y revisa Live y Logs. |
| Dice que no tienes acceso | Código antiguo, otro bot o una segunda instancia con el mismo token. Comprueba /version. |
| No reconoce al administrador | OWNER_ID debe ser el número devuelto por /id, sin @ ni espacios. |
| No aparece el canal | Permisos del bot y una nueva publicación en el canal. |
| No copia al canal | ARCHIVE_CHAT_ID, permisos, /estado y /pendientes. |
| Pierde etiquetas/registros | Configura DATABASE_URL para persistencia automática. |
| Solo falla cierto enlace | Comprueba contenido público y multimedia disponible; prueba otra publicación. |
| Error al arrancar tras actualizar | Verifica que usaste la misma versión de todos los archivos y comprueba Logs en Render. |

No hace falta dejar encendida tu computadora. El plan gratuito no garantiza disponibilidad continua ni descargas ilimitadas.

## Referencias

- https://render.com/docs/free
- https://render.com/docs/web-services
- https://neon.com/docs/introduction/plans
- https://neon.com/docs/connect/connect-from-any-app
- https://core.telegram.org/bots/api
- https://docs.python-telegram-bot.org/en/stable/
- https://github.com/yt-dlp/yt-dlp
- https://docs.fxembed.com/
