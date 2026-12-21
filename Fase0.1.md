# Fase 0.1 — Credenciales y cuentas
## Objetivo
Dejar listas y verificadas todas las cuentas, claves y accesos que el sistema necesita, sin escribir código de negocio.
Criterio de aceptación
Checklist completo + poder iniciar sesión/SSH en cada servicio. La prueba automatizada de credenciales la hacemos en 0.2 con el esqueleto (así lo hacemos una sola vez y con tests).
Riesgos de esta fase
- Publicar mal la app OAuth → refresh token de 7 días.
- Activar billing sin querer en Google → rompe el costo cero.
- Perder el App Password o la clave SSH.
- Crear la VM Oracle ahora y que la reclamen por idle antes de usarla.
Regla: no me pegues secretos en el chat. Guardalos en un gestor de contraseñas y, en 0.2, los pasamos a `.env.dev`/`.env.prod` con permisos 600 (hoy: `.env.dev` para desarrollo).

## Estado (2026-12-15)
- Bloque A: **completado**, con 2FA activado y acceso de dueño del canal confirmados. La app OAuth quedó en **Testing** (Google exigió verificación para publicar) → **plan B activado: reauth semanal**. Implicaciones: refresh token dura 7 días; en 0.2 hay que hacer `cli authorize` repetible y avisar por email/panel cuando el token esté por vencer.
- Bloque B: **completado y probado**. La API key tiene el formato nuevo (`AQ…`, no `AIza…`). `gemini-2.0-flash` ya no existe para usuarios nuevos → `GEMINI_MODEL=gemini-3.5-flash` (probado con una llamada mínima, free tier, $0).
- Bloque C: **completado y probado**. Login SMTP con STARTTLS OK (sin enviar emails).
- Bloque D: **pendiente** (Oracle: cuenta, bucket `ycr-backups`, clave SSH). Ver nota abajo.
- Bloque E: **completado** en PC y celular (MagicDNS/HTTPS certificates a verificar en la VM, Fase 5).
- Bloque F: **completado**. Secretos en `.env.dev` con permisos `600` (separado de `.env.prod` desde el paso 0.4); `ADMIN_PASSWORD_HASH` se genera en Fase 3.3.
- Prueba de credenciales: `python scripts/check_credentials.py` (manual, no corre en `pytest`; valida formato local + 1 llamada Gemini + login SMTP).

### Bloque D — pendiente
La cuenta de Oracle Cloud sigue sin resolverse. Queda como único ítem abierto de 0.1; el resto del checklist está cerrado.

## Bloque A — Google Cloud + YouTube + OAuth
1. Entrá a https://console.cloud.google.com/ y creá un proyecto nuevo: youtube-comment-responder.
2. Sin billing: verificá en Billing que el proyecto no tenga cuenta de facturación asociada.
3. Habilitá YouTube Data API v3:
https://console.cloud.google.com/apis/library/youtube.googleapis.com
4. Configurá OAuth consent screen:
- User type: External.
- App name: YouTube Comment Responder.
- Support email y developer contact: tu email.
- Scopes: agregá https://www.googleapis.com/auth/youtube.force-ssl (permisos completos; se usa contra el canal de desarrollo — PLAN §11.4, nota del 2026-12-20).
- Test users: agregá tu cuenta de Google.
5. Creá el OAuth Client ID:
- Tipo: Web application.
- Nombre: ycr-local.
- Redirect URIs:
- http://localhost:8000/auth/callback
- http://127.0.0.1:8000/auth/callback
- Guardá Client ID y Client Secret.
6. En OAuth consent screen, tocá Publish App.
- Debe quedar en In production (aunque diga "unverified").
- Si te obliga a verificar y no te deja publicar, dejalo en Testing y avisame: activamos el plan B (reauth semanal).
- Al autorizar, es normal ver “Google hasn’t verified this app” → Advanced → continuar.
Qué guardar: Client ID, Client Secret, tipo de app, redirect URIs, estado de publicación.
Errores comunes:
- Redirect URI con https o con otro puerto → redirect_uri_mismatch.
- Scope de más (ej. youtube completo) → más fricción de verificación.
- Publicar sin agregarte como test user antes → no pasa nada, pero conviene.

## Bloque B — Gemini (free tier)
1. Entrá a https://aistudio.google.com/apikey
2. Creá una API key en un proyecto sin billing.
3. (Recomendado) Restringí la key a Generative Language API:
Google Cloud Console → APIs & Services → Credentials → tu key → API restrictions.
4. Verificá que el proyecto siga en Free tier (sin cuenta de facturación).
Qué guardar: GEMINI_API_KEY.
Ojo: si agregás billing, pasás a Tier 1 y puede haber cargos. No lo hagas.

## Bloque C — Gmail SMTP
1. Activá verificación en 2 pasos en la cuenta de Google que va a enviar los emails:
https://myaccount.google.com/security
2. Entrá a https://myaccount.google.com/apppasswords
3. Creá una App Password con el nombre YouTube Comment Responder.
4. Guardá la contraseña de 16 caracteres.
Qué guardar: GMAIL_USER y GMAIL_APP_PASSWORD.
Si usás Advanced Protection: puede que App Passwords esté bloqueado. Alternativa: crear una cuenta Gmail dedicada solo para enviar (y que los emails lleguen a tu cuenta principal). Avisame si es tu caso.

## Bloque D — Oracle Cloud
Ajuste importante: la VM la creamos en la Fase 5, no ahora. Si la creás hoy y queda idle, Oracle puede reclamarla antes de que la usemos. En 0.1 solo creamos la cuenta, el bucket y la clave SSH.
1. Creá la cuenta en https://signup.cloud.oracle.com/
- Elegí bien la home region (no se cambia fácil). Para Argentina: São Paulo o Santiago.
- Tarjeta solo para verificación; no se cobra salvo upgrade.
2. Confirmá que la cuenta quedó en Always Free (no hagas upgrade a PAYG).
3. Creá un Object Storage bucket:
- Nombre: ycr-backups.
- Tier: Standard.
- Región: la home region.
4. Generá un par de claves SSH para la futura VM:
ssh-keygen -t ed25519 -C "ycr-oracle" -f ~/.ssh/ycr_oracle
5. Guardá: tenancy, home region, namespace del bucket, nombre del bucket, ruta de la clave SSH.
Errores comunes:
- Elegir mal la región → no se puede mover después.
- Intentar crear la VM A1 y recibir “out of host capacity” → normal; se reintenta en Fase 5.
- Abrir puertos 80/443/8000 → no hace falta; Tailscale resuelve el acceso.

## Bloque E — Tailscale
1. Creá una cuenta gratuita en https://tailscale.com/
2. Instalá Tailscale en tu PC y en tu celular.
3. En el admin console → DNS → habilitá MagicDNS y HTTPS certificates.
https://login.tailscale.com/admin/dns
4. Verificá que ambos dispositivos aparezcan conectados.
Qué guardar: nombre de la tailnet y hostname que vas a usar para la VM (ej. ycr-vm).

## Bloque F — Secretos locales
Generá estos valores en tu máquina y guardalos en el gestor de contraseñas:
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
python -c "import secrets; print(secrets.token_urlsafe(48))"
python -c "import secrets; print(secrets.token_urlsafe(48))"
- FERNET_KEY → cifra el refresh token de YouTube.
- HMAC_SECRET → firma los links de los emails.
- SESSION_SECRET → sesión del panel.
- ADMIN_PASSWORD → elegí una contraseña fuerte; el hash Argon2 lo generamos en 0.2.
No los pegues acá. En 0.2 creamos `.env.dev` con chmod 600.

## Checklist de cierre 0.1 (2026-12-15)
- ☑ Proyecto Google Cloud sin billing.
- ☑ YouTube Data API v3 habilitada.
- ☑ OAuth consent External + app publicada (queda en Testing → plan B: reauth semanal).
- ☑ OAuth Client ID/Secret guardados.
- ☑ Gemini API key guardada, sin billing y probada (`gemini-3.5-flash`).
- ☑ Gmail 2FA + App Password guardada y probada (login SMTP).
- ☐ Oracle cuenta Always Free + bucket ycr-backups + clave SSH → **pendiente**.
- ☑ Tailscale en PC y celular (MagicDNS/HTTPS a verificar en la VM).
- ☑ FERNET_KEY, HMAC_SECRET, SESSION_SECRET y ADMIN_PASSWORD guardados (`.env.dev` 600).
- ☑ `YOUTUBE_CHANNEL_ID` y `EMAIL_TO` cargados en `.env.dev`.

## Nota (2026-12-17) — scope de solo lectura

El scope vigente de la app pasó a `youtube.readonly` (Fases 0–3; PLAN §11.4). Pasos manuales pendientes en Google Cloud → OAuth consent screen:
1. Agregar el scope `https://www.googleapis.com/auth/youtube.readonly`.
2. Quitar `https://www.googleapis.com/auth/youtube.force-ssl` (se re-agrega en la Fase 4).
3. Correr de nuevo `python -m app.cli authorize` para que el token almacenado quede de solo lectura (el actual todavía tiene `force-ssl`).

## Nota (2026-12-20) — cuenta de desarrollo (reemplaza a las dos anteriores)

Se usa una **segunda cuenta de YouTube** para desarrollar y testear; el canal real se conecta recién al final del proyecto (PLAN §11.4). La app pide ahora `youtube.force-ssl` (leer y responder) y las lecturas siguen por API key. Pasos manuales:
1. Google Cloud → OAuth consent screen → Scopes: dejar `https://www.googleapis.com/auth/youtube.force-ssl` (puede quitar `youtube.readonly`, ya no hace falta).
2. OAuth consent screen → Test users: **agregar el email de la cuenta de desarrollo** (si no está, el flujo de authorize falla).
3. Conseguir el channel id (`UC…`) del canal dev: YouTube → tu canal → Configuración o `https://www.youtube.com/channel/<UC…>`; ponerlo en `.env.dev` → `YOUTUBE_CHANNEL_ID` (hacerlo **antes** de reautorizar: el token queda guardado contra el `channel_id` configurado).
4. ~~Crear la API key~~ **hecho 2026-12-21**: `YOUTUBE_API_KEY` cargada en `.env.dev` y verificada con `check_credentials.py`.
5. DB: la del canal real quedó respaldada como `data/app.db.bak-canal-real`. Desde el paso 0.4 la de desarrollo es **`data/dev.db`** (creada con `APP_ENV=dev alembic upgrade head` el 2026-12-21); `data/app.db` queda reservada para producción.
6. ~~Correr authorize con la cuenta de desarrollo~~ **hecho 2026-12-21**: `APP_ENV=dev uv run python -m app.cli authorize` guardó el token `force-ssl` en `data/dev.db` contra el canal dev `UCSskora…` (verificado: distinto del real `UCGl2Bml…`).
7. Verificar con `APP_ENV=dev uv run python scripts/check_credentials.py` — **hecho 2026-12-21**: YouTube API key y Gmail en verde; **Gemini pendiente de reintento** (503/timeout externos).

**Al terminar el proyecto:** procedimiento "Cambio a la cuenta de producción" en PLAN §11.4 (backup → `YOUTUBE_CHANNEL_ID` real → authorize con la cuenta real → checkpoint).