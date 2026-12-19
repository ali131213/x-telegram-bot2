# HotDeliveryBot v1.5 · Avisos solo cuando tú decidas

19 de diciembre de 2026 · Mismo bot de X, mismo canal y mismo servicio de Render.

**El bot nunca inicia un aviso por su cuenta.** Un reinicio, un despliegue, una recuperación o una descarga no generan avisos. Escribir el comando solo prepara la vista previa. La difusión requiere que pulses **Enviar**.

## 1. Actualiza el servicio que ya tienes

1. En el chat del bot, consulta `/version`. Si responde, guarda las etiquetas que hayas añadido con `/exportaralias`. En Render conserva las variables de **Environment**, en especial BOT_TOKEN, OWNER_ID, ARCHIVE_CHAT_ID y, si las usas, DATABASE_URL, WEBHOOK_SECRET y USER_ALIASES_JSON. El valor de USER_ALIASES_JSON para una base nueva es el contenido JSON de la exportación.
2. Antes de desplegar, ten en cuenta que Render Free descarta el disco local al redesplegar, reiniciar o entrar en reposo. Si usas PostgreSQL y mantienes DATABASE_URL, se conserva la tabla de personas de esa base. Si usas SQLite en Render, consulta el apartado 3 para recuperar tus contactos. Las copias ya publicadas en Telegram no dependen del disco de Render.
3. Descomprime el ZIP. Entra en **x_telegram_bot**. Abre en GitHub el repositorio y la rama que usa Render, en la carpeta donde está el Dockerfile. El repositorio debe ser privado si contiene tus IDs y etiquetas.
4. Elige **Add file → Upload files**. Sube todos los archivos de la fila que te corresponda en una sola operación:

| Versión anterior | Archivos del programa que debes subir |
| --- | --- |
| v1.4 | **avisos.py** (nuevo), **app.py**, **server.py**, **storage.py** |
| v1.3 | Los cuatro anteriores y **workflow.py** |
| Otra o desconocida | Contenido completo de la carpeta **x_telegram_bot**. Conserva el catálogo si personalizaste usuarios_iniciales.json. |

5. Los archivos con el mismo nombre y ruta se reemplazan. Asegúrate de que **avisos.py** quede junto a **app.py**. No subas el ZIP, carpetas anidadas ni un .env real. Si tu repositorio ejecuta las pruebas al hacer cambios, sube también el contenido de **tests/** en esa carpeta.
6. Pulsa **Commit changes**. En [Render](https://dashboard.render.com/) comprueba que empiece a instalarse el commit. Si no, selecciona **Manual Deploy → Deploy latest commit**. Conserva Docker, el arranque con **python server.py** y el control de salud en **/health**. No hacen falta dependencias ni servicios adicionales.
7. Cuando figure **Live**, envía **/version**. Debe mostrar **v1.5**. Si el bot no responde, abre la dirección pública del servicio con **/health** al final y revisa **Logs**. El mensaje de arranque esperado es “X v1.5 · Webhook activo”. La sección 5 de ACTUALIZAR_v1_4.md amplía el diagnóstico.

## 2. Enviar o cancelar

En el chat privado, desde la cuenta definida en **OWNER_ID**:

- **/anunciar** prepara este aviso:

> 🟢 HotDeliveryBot está activo.
>
> Ya puedes enviarme enlaces de X/Twitter para descargar videos y fotos.

- Para escribir otro, usa por ejemplo **/anunciar El bot estará en mantenimiento hasta las 8:00 p. m.** El texto puede tener varias líneas. No se incluyen el comando, tu nombre, la lista de personas ni los botones en el mensaje que recibe cada contacto.

La vista previa muestra el total y las etiquetas o IDs de los destinatarios. Si la lista es larga se recorta la parte visible, no el total. Pulsa **Cancelar** para probar sin enviar. Si pulsas **Enviar a 4**, se intentará enviar un mensaje privado a cada uno de los cuatro chats de esa vista previa.

- El aviso estándar comprueba la descarga de una foto pública de X antes de salir. Se usa el descargador del bot, se elimina el archivo de prueba y no se publica la foto. Si hay una descarga en curso, el comprobador no está listo o la prueba falla, el aviso no sale. Consulta **/estado** y vuelve a preparar el aviso cuando lo decidas.
- El texto personalizado se puede enviar también durante una interrupción de X. No requiere comprobar X, salvo si es idéntico al aviso estándar.
- Los botones vencen en cinco minutos. Una nueva vista previa invalida la anterior. El bot consume la confirmación una sola vez. Si se reinicia, no recupera botones ni reanuda difusiones interrumpidas.
- El informe privado indica envíos aceptados por Telegram, chats sin acceso, fallos, resultados inciertos y omisiones. No equivale a una confirmación de lectura. No hay reintentos programados. Si Telegram pide expresamente una espera de hasta 10 segundos, se permite un segundo intento dentro del mismo envío. Una respuesta incierta no se reenvía.
- La prueba de una foto confirma que funcionó esa descarga, no que cada video de X esté disponible. Los anuncios no se retiran mediante el comando de retiro de descargas. Usa **Cancelar** si tienes dudas antes de enviar.

## 3. Quién recibe el aviso

Se usan los IDs de los chats privados registrados en la base, con o sin @usuario y con o sin etiqueta. Se excluyen tu propia cuenta, la cuenta del bot, el canal, los grupos y los bloqueos conocidos. Cada ID aparece una vez. Los contactos nuevos que escriban después de la vista previa no se añaden a ese envío.

**Si falta alguien:** pídele que le escriba al bot o envíe **/start** y vuelve a preparar el aviso. Una etiqueta por sí sola no prueba que la persona haya iniciado un chat. No hace falta ninguna variable adicional cuando la base ya contiene a los usuarios.

**Si Render perdió los chats anteriores:** puedes restaurar únicamente IDs de personas que ya usaron este mismo bot. En Render → Environment, añade la variable opcional **NOTICE_USER_IDS** con IDs separados por comas, sin comillas. Para tu lista anterior de Bry, Rey, Just y Ed, si esos siguen siendo los cuatro destinatarios, el valor es:

```text
5903468097,1832797010,1718102871,1877482179
```

No incluyas el ID del canal. Esta lista se suma a los registros que ya existan, no los sustituye ni limita quién puede descargar. Guardar la variable no envía nada. Alguien que nunca inició el bot o que lo bloqueó puede no admitir mensajes. Revisa el total antes de confirmar. Si tu base de datos se pierde, las preferencias de bloqueo conocidas localmente también pueden perderse; Telegram sigue aplicando el bloqueo.

Si lo que quieres es comprobar el estado solo para ti, sigue usando **/estado**. Si envías **/anunciar** como administrador también queda el registro del comando en el archivo, igual que los demás comandos privados de la v1.4. Al cancelar no se envía el aviso a los usuarios.

## Referencias

[Telegram: chats con bots](https://core.telegram.org/bots#how-do-bots-work) · [Botones de confirmación](https://core.telegram.org/bots/api#inlinekeyboardbutton) · [Límites de Telegram](https://core.telegram.org/bots/faq#broadcasting-to-users) · [Render Free](https://render.com/docs/free) · [Despliegues](https://render.com/docs/deploys)
