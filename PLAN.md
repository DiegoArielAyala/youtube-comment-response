# PLAN — YouTube Comment Responder

**Versión:** 1.0  
**Fecha:** 2026-12-10  
**Estado:** aprobado para implementación por fases  
**Dueño:** un solo canal de YouTube  
**Costo objetivo:** $0 (free tier estricto)

---

## 1. Resumen

Aplicación que corre 24/7 en una VM **Oracle Cloud Always Free**, detecta comentarios nuevos en **todos los videos de un canal**, genera un borrador de respuesta con **Google Gemini (free tier)** imitando el estilo del youtuber, y envía **un email por comentario** con opciones de **publicar (2 clics: el link abre la página de revisión y un `POST` confirmado publica; deshacer 5 min)**, **editar** y **no responder**. **Nada se publica sin una acción humana explícita.**

El panel de revisión se expone de forma **privada mediante Tailscale Serve** (sin dominio, sin costo, sin puertos públicos).

---

## 2. Decisiones cerradas

| Área | Decisión |
|---|---|
| Backend | Python 3.11+ / FastAPI / Uvicorn |
| Base de datos | SQLite + SQLAlchemy 2.0 |
| IA | Google Gemini, **solo free tier** |
| Email | Gmail SMTP + App Password |
| Hosting | Oracle Cloud Always Free (Ampere A1, 2 OCPU / 12 GB) |
| Acceso al panel | Tailscale Serve (privado, URL estable `*.ts.net`) |
| Auth | Admin único + capa de red + links firmados (sin registro de usuarios) |
| Alcance | 1 canal, todos los videos, top-level + respuestas dirigidas al youtuber |
| Estilo | Bootstrap desde historial + perfil versionado + auto-actualización por ediciones |
| Publicación | 2 clics desde email (link → página de revisión → `POST` de confirmación, §11.5) + deshacer 5 minutos |
| Backups | Oracle Object Storage + PC/NAS por Tailscale |
| Reclaim de Oracle | Aceptado, con backups, healthcheck y runbook |
| Costo | $0, sin billing en Google, sin upgrade en Oracle |

---

## 3. Alcance y no-alcance

### Incluido
- Comentarios **nuevos de terceros** en todos los videos del canal.
- Comentarios top-level.
- Respuestas directas a comentarios del youtuber.
- Spam (respuesta corta y genérica) y emoji-only (respuesta con emoji del estilo).
- Email por cada comentario, con publicar / editar / no responder.
- Aprendizaje de estilo desde respuestas históricas y ediciones.
- Publicación con aprobación humana y deshacer.
- Panel privado, auditoría, backups, monitoreo y runbook.

### Fuera de alcance (por ahora)
- Multi-canal y multiusuario.
- Live chat, estrenos y posts de comunidad (otra API).
- Responder todo el árbol de replies (solo top-level y dirigidas al youtuber).
- Fine-tuning de modelos (no disponible en free tier).
- Auto-publicación sin humano.
- Cualquier servicio pago.

---

## 4. Flujo funcional

```
Scheduler (cada 30–60 min) o botón "Revisar ahora"
        │
        ▼
YouTube Data API: threads del canal (paginado)
        │
        ▼
Construir árbol del thread + leer TODAS las replies
        │
        ▼
Filtros:
  - excluir comentarios propios
  - excluir ya respondidos (YouTube o servicio)
  - excluir resueltos
  - excluir ya procesados (dedup)
        │
        ▼
Clasificación local:
  - emoji-only  → respuesta local con paleta de emojis (sin IA)
  - resto       → Gemini (normal / pregunta / spam)
        │
        ▼
Guardar borrador + email (1 por comentario)
        │
        ▼
Humano:
  - Publicar (2 clics: link → página de revisión → `POST` confirmado) → comments.insert → deshacer 5 min
  - Editar → página web → guardar/publicar
  - No responder → estado resolved (no vuelve)
        │
        ▼
Auditoría + aprendizaje de estilo (diffs)
```

---

## 5. Arquitectura

```
┌────────────────────── Oracle Cloud VM (Always Free) ──────────────────────┐
│                                                                           │
│  Uvicorn/FastAPI (127.0.0.1:8000)                                        │
│    ├── Panel + rutas de revisión                                          │
│    ├── APScheduler (cada 30–60 min)                                       │
│    ├── pipeline: YouTube → filtros → Gemini → DB → Gmail                   │
│    └── SQLite (data/app.db)                                               │
│                                                                           │
│  systemd (servicio no-root)                                               │
│  Tailscale Serve → HTTPS privado *.ts.net                                 │
│  Backups → Oracle Object Storage + PC/NAS                                  │
│  Healthcheck → healthchecks.io                                            │
└───────────────────────────────────────────────────────────────────────────┘
```

**Principios:**
- Uvicorn escucha solo en `127.0.0.1`; no hay puertos públicos.
- Tailscale es la única vía de acceso al panel.
- SQLite es suficiente para 1–2 comentarios/día (margen a 50/día).
- El scheduler corre dentro del proceso; un lock evita ciclos solapados.

---

## 6. Modelo de datos

Todas las tablas llevan `channel_id` para facilitar una futura expansión.

| Tabla | Campos principales |
|---|---|
| `channels` | `id`, `channel_id` (UC…), `title`, `refresh_token_enc`, `access_token_enc`, `token_expires_at`, `watermark_at`, `last_synced_at` |
| `videos` | `id`, `video_id`, `channel_id`, `title`, `published_at`, `comments_disabled`, `last_checked_at` |
| `comments` | `id`, `comment_id` (unique), `thread_id`, `parent_id`, `depth`, `video_id`, `channel_id`, `author_channel_id`, `author_name`, `text`, `language`, `published_at`, `status`, `youtube_reply_exists`, `fetched_at` |
| `drafts` | `id`, `comment_id` (unique), `model`, `prompt_version`, `text_original`, `text_edited`, `language`, `category`, `length`, `confidence`, `tokens_in`, `tokens_out`, `created_at` |
| `decisions` | `id`, `draft_id`, `action` (`publish`/`edit`/`reject`/`resolve`/`undo`), `decided_at`, `published_comment_id`, `error` |
| `approval_tokens` | `id`, `draft_id`, `action`, `token_hash`, `expires_at`, `used_at` |
| `style_profiles` | `id`, `version`, `profile_json`, `source`, `created_at`, `active` |
| `style_examples` | `id`, `channel_id`, `comment_id`, `text`, `source` (`history`/`edited`), `language`, `created_at` |
| `settings` | `key`, `value` (JSON) |
| `runs` | `id`, `started_at`, `finished_at`, `threads_scanned`, `new_comments`, `drafts_created`, `emails_sent`, `ai_calls`, `errors`, `quota_estimate` |
| `audit_log` | `id`, `actor`, `action`, `entity`, `entity_id`, `metadata`, `created_at` |

**Estados de comentario:** `new → drafted → published / rejected / resolved / failed / ignored`.

**Reglas:**
- `comment_id` único: nunca se procesa dos veces.
- `drafts.comment_id` único.
- `resolved` es permanente hasta reapertura manual.
- `published` guarda el `published_comment_id` para idempotencia y undo.

---

## 7. Integraciones

### 7.1 YouTube Data API v3

- **Lectura:** API key de Google Cloud restringida a YouTube Data API v3 (`YOUTUBE_API_KEY`). Google acepta API key para `commentThreads.list` y `comments.list` públicos **sin OAuth**; una API key **no puede escribir** y las lecturas siguen funcionando aunque el token OAuth venza.
- **OAuth:** `youtube.force-ssl` — scope con todos los permisos (leer y responder): es el único que aceptan `commentThreads.list`/`comments.list` cuando se piden con OAuth (con `youtube.readonly` da 403 `insufficientPermissions`) y el único que permite `comments.insert`/`comments.delete`. **Se autoriza contra el canal de desarrollo** hasta el final del proyecto (§11.4): el cambio a la cuenta real es `YOUTUBE_CHANNEL_ID` + re-autorización + checkpoint del usuario. El guard de código (§11.4) sigue bloqueando todo lo que no sea leer, insertar tras aprobación humana o undo.
- **Descubrimiento:** `commentThreads.list` con `allThreadsRelatedToChannelId`, `part=snippet,replies`, `order=time`, paginado.
- **Replies completas:** `comments.list?parentId=<id>&maxResults=100` paginado, para detectar participación del youtuber y respuestas anidadas.
- **Publicar:** `comments.insert` con `parentId` y `textOriginal`.
- **Deshacer:** `comments.delete` con el id publicado.
- **Cuota:** list = 1 unidad/página; insert = 50; delete = 50. Techo diario ~190 respuestas.
- **Detección de ya respondido:**
  - YouTube: existe una reply del youtuber posterior al comentario.
  - Servicio: estado `published` o `resolved` en DB.
- **Watermark:** primera ejecución fija la marca en el comentario más reciente para no inundar de emails. `backfill` explícito para procesar historial.
- **OAuth:** app External publicada como **no verificada** (sale de Testing y evita el refresh token de 7 días). Si Google exige verificación, plan B: reautorización semanal + alerta `invalid_grant`.
- **Límite:** 100 refresh tokens por cuenta por client ID (irrelevante para uso personal).

### 7.2 Gemini (free tier)

- SDK `google-genai`; modelo Flash vigente con free tier, **nombre en configuración**.
- Proyecto sin billing. `FREE_TIER_ONLY=true` obligatorio.
- Topes: 50 llamadas/día, 5 por ciclo, `max_output_tokens` bajo, input truncado a 1500 caracteres.
- Una llamada por comentario (excepto emoji-only, que es local).
- Backoff ante `429`; sin reintentos que multipliquen costo.
- Sin fallback a modelos pagos; sin embeddings salvo que sean gratuitos.
- **Privacidad:** no se envían nombres ni IDs de autores, solo texto del comentario y contexto del video.

### 7.3 Gmail SMTP

- `smtp.gmail.com:587`, STARTTLS.
- Requiere 2FA + **App Password** de 16 caracteres.
- Remitente y destinatario: la misma cuenta.
- Un email por comentario; HTML + texto plano.
- Si hay muchos comentarios en un ciclo, se limita el envío y se encola el resto (configurable).

### 7.4 Tailscale

- **Serve** (privado): solo dispositivos de la tailnet acceden al panel.
- URL estable `https://<hostname>.<tailnet>.ts.net`.
- Instalar en VM, PC y celular.
- Mantener el hostname fijo para que los links de emails sigan válidos tras una reprovisión.

### 7.5 Oracle Cloud Always Free

- Ampere A1: **2 OCPU / 12 GB** (corrección respecto a versiones previas).
- 200 GB block + 20 GB object + 10 TB egress.
- Puerto 25 bloqueado; Gmail usa 587 → sin problema.
- Tarjeta solo para verificación; **nunca upgrade**.
- **Reclaim de idle:** posible si el percentil 95 de CPU/red < 20% y (A1) memoria < 20% durante 7 días. Se acepta el riesgo con backups + runbook.

---

## 8. Aprendizaje de estilo

El free tier no permite fine-tuning; el aprendizaje se hace por contexto.

### 8.1 Bootstrap
- Leer las respuestas históricas del youtuber (filtrando `authorChannelId`).
- Guardar hasta `STYLE_BOOTSTRAP_MAX_EXAMPLES` (default 200) como `style_examples`.
- Si no hay historial suficiente, cargar 10–20 ejemplos manuales.

### 8.2 Perfil de estilo v1
Una llamada a Gemini genera un JSON con:
- idioma(s), tono, formalidad/cercanía, humor.
- distribución de longitud (corto/medio/largo).
- saludos, despedidas, muletillas, puntuación.
- paleta de emojis y frecuencia.
- qué hace y qué evita.
- política frente a spam y emoji-only.
- ejemplos representativos.

### 8.3 Generación
- Prompt = instrucciones fijas + perfil activo + 5–8 ejemplos similares (idioma/tema) + comentario delimitado como dato no confiable.
- Salida JSON: `categoria`, `respuesta`, `idioma`, `longitud`, `confianza`.
- **Sin sugerencia de "no responder"**: siempre se genera borrador; el humano decide.

### 8.4 Feedback loop
- Cada edición guarda `text_original` vs `text_edited` (diff).
- Cada 10 ediciones o 7 días (lo que ocurra primero) se recalcula el perfil con una llamada a Gemini.
- Perfil nuevo = nueva versión; se conserva la anterior y se puede revertir desde el panel.
- Las respuestas editadas pasan a ser ejemplos de mayor peso.

### 8.5 "Que no parezca IA"
- Prohibiciones explícitas: "¡Gracias por tu comentario!", "Como IA…", "Espero que esto ayude", listas, cortesía excesiva, em-dashes (salvo que el estilo los use).
- Imitar longitud, registro, saludos y emojis reales.
- Post-proceso: quitar Markdown si el youtuber no lo usa, recortar, preservar emojis.
- **Caveat:** no se puede garantizar al 100%; la aprobación humana es el filtro final.

---

## 9. Generación de respuestas por categoría

| Categoría | Detección | Generación | IA |
|---|---|---|---|
| Normal | Texto con contenido | Respuesta fiel al estilo | Sí |
| Pregunta | Signos/interrogación o clasificación del modelo | Respuesta útil y fiel al estilo | Sí |
| Spam | Heurísticas locales (links, promesas, repetición, mayúsculas, keywords) + clasificación del modelo | Respuesta muy corta y genérica, adaptada al estilo | Sí |
| Emoji-only | Solo emojis/espacios | Emoji de la paleta del estilo | No (local) |

**Precedencia:** emoji-only > spam > pregunta > normal.

**Emoji-only sin paleta:** usar `DEFAULT_EMOJI_REPLY` configurable; si está vacío, respuesta corta configurable.

**Nota:** todos los comentarios nuevos de terceros generan email, incluidos spam y emoji-only.

---

## 10. Email y revisión

### 10.1 Contenido del email
- Autor, título del video, texto del comentario, link al comentario.
- Borrador completo, categoría, idioma y confianza.
- Botones:
  - **✅ Publicar** (abre la página de revisión; confirmar con `POST` — 2 clics, §11.5) + deshacer 5 min
  - **✏️ Editar** (abre el panel)
  - **🚫 No responder** (estado `resolved`)
- Versión texto plano de respaldo.

### 10.2 Links
- Firmados con HMAC-SHA256: `draft_id | action | channel_id | exp | nonce`.
- Un solo uso; expiración 72 h; hash guardado en DB.
- Acciones mutantes por `POST`; el link del email **no publica directo**: abre la página de revisión (§11.5) y la acción se ejecuta con el `POST` de confirmación. Sin JS, la página ofrece un botón que envía ese `POST`; el panel es privado vía Tailscale.
- `Referrer-Policy: no-referrer` para no filtrar tokens.
- Rate limiting y auditoría.

### 10.3 Publicación y deshacer
- `GET /p/{token}` **solo muestra** la página de revisión (comentario, borrador y botón de confirmación); nunca publica (§11.5).
- Publicar = `POST` de confirmación con el token de acción → reverificación de estado → `comments.insert`.
- Página de resultado: texto publicado, link a YouTube, **"Deshacer (05:00)"**.
- Undo = `POST` → `comments.delete` + estado `pending` + auditoría (el `GET` solo muestra la página).
- Si el token se reabre: muestra estado y undo mientras siga vigente.
- Si falla la publicación: estado `failed`, error visible y alerta.

### 10.4 Panel
- Pendientes, historial, resueltos, runs, ajustes, perfil de estilo.
- Editor con contador y vista previa.
- Botón "Revisar ahora".
- Auth: password admin (Argon2) + sesión + CSRF + rate limit.
- Capa de red: Tailscale Serve.

---

## 11. Seguridad

### 11.1 Modelo actual (un canal)
- **No hay registro de usuarios.** No es inseguro por sí mismo: no existe frontera multi-tenant.
- Riesgos reales: panel expuesto, links de acción, robo de tokens.
- Controles:
  - Tailscale Serve (sin exposición pública).
  - Password admin + sesión HttpOnly/Secure/SameSite + CSRF + lockout.
  - Links HMAC, un solo uso, expiración, binding a draft/canal/acción.
  - Tokens OAuth cifrados con Fernet; clave en `.env.dev`/`.env.prod` (600).
  - Aislamiento por cuenta: desarrollo y testing contra un canal de descarte; token `force-ssl` (leer y responder) solo contra ese canal hasta la Fase final (§11.4). Lecturas por API key + guard de allowlist.
  - Uvicorn en `127.0.0.1`; SSH solo con clave; systemd no-root.
  - Auditoría de cada acción.
  - Backups cifrados.

### 11.2 Protección de la IA
- **No existe endpoint que acepte prompts.** Solo `generar_respuesta(comentario, contexto, estilo)`.
- Prompt fijo del servidor; el comentario se delimita como dato no confiable.
- El modelo **no tiene tools** ni acceso a red/DB: una inyección solo puede producir un mal borrador, que el humano revisa.
- Input truncado y sanitizado; salida validada contra esquema.
- API key server-side, proyecto dedicado, rotación si se filtra.
- Topes diarios y por ciclo; sin fallback pago.

### 11.3 Expansión futura (multi-canal)
Antes del canal #2 o de una segunda persona:
- `users`, `channel_members (user_id, channel_id, role)`.
- Login con Google + verificación de pertenencia.
- Tokens OAuth por canal, cifrados con clave por tenant.
- Checks de autorización en cada ruta y job.
- Auditoría por tenant.

**Dato clave:** un token OAuth de YouTube solo publica en el canal que lo autorizó. La separación multi-canal la da YouTube + los checks de membership.

### 11.4 Canal de solo lectura: prohibiciones de escritura

**Regla:** ni el agente de desarrollo ni la aplicación (durante el desarrollo o ya desplegada) pueden editar, eliminar ni degradar nada del canal de YouTube fuera de las dos únicas excepciones de la Fase 4.

**Prohibido siempre:**
- Editar, eliminar o subir videos, playlists, miniaturas, subtítulos o cualquier recurso del canal (`videos.*`, `playlistItems.*`, `captions.*`, `thumbnails.*`, `channels.*`, `search`, etc.).
- Moderar, ocultar, marcar como spam, editar o eliminar comentarios de terceros (`commentThreads.modify`, `comments.moderate`, `comments.setModerationStatus`, `comments.update`, y `comments.delete` sobre cualquier comentario no publicado por este servicio).
- Cualquier otro endpoint de la YouTube Data API no listado abajo.

**Únicas escrituras permitidas (solo desde la Fase 4, nunca antes):**
- `comments.insert`: publicar un borrador tras aprobación humana explícita (invariante 1).
- `comments.delete`: únicamente como **undo de 5 minutos** de un comentario **publicado por este servicio**, accionado por el dueño del canal mediante el link firmado — el link **solo abre la página de revisión** (§11.5) y la confirmación es el `POST` del dueño. No existe borrado posterior, ni masivo, ni de comentarios ajenos, en ningún caso.

**Mecanismos (defensa en profundidad, todos obligatorios):**
1. **Cuenta de desarrollo:** todo el desarrollo y testing corre contra un **canal de descarte** (`YOUTUBE_CHANNEL_ID` = canal dev, decisión 2026-12-20). El canal real no se conecta hasta que el servicio esté terminado; el cambio se hace con el procedimiento de abajo. El peor caso posible de un error o de un token filtrado es el canal dev.
2. **Credencial de lectura sin poder de escritura:** las lecturas usan una API key restringida a YouTube Data API v3 — por diseño de Google no puede escribir — y las lecturas siguen aunque el token OAuth venza (§7.1).
3. **Guard de allowlist:** `app/youtube_guard.py` envuelve el service de `googleapiclient`; todo recurso o método fuera de la lista lanza `YouTubeGuardError`. `YouTubeClient` y `build_service` siempre pasan por él.
4. **Tests que fijan la lista:** `tests/test_youtube_guard.py` verifica que recursos bloqueados (`videos`, `channels`, …) y métodos bloqueados (`comments.delete`, `commentThreads.modify`, …) fallan, y que el allowlist sigue siendo de solo lectura.
5. **Checkpoint por extensión:** la Fase 4 solo puede agregar `comments.insert` y `comments.delete` al allowlist, con aprobación del usuario (§15 Fase 4).
6. **Desarrollo:** prohibido escribir o ejecutar scripts que muten el canal (`AGENTS.md` §15); toda prueba con la API real es de solo lectura salvo las acciones aprobadas de la Fase 4.

**Cambio a la cuenta de producción (al final del desarrollo):**
1. Backup de `data/app.db` y `.env.prod`.
2. Poner el `YOUTUBE_CHANNEL_ID` real en `.env.prod` (hoy está vacío a propósito).
3. Consent screen: verificar que el email de la cuenta real esté en *Test users*.
4. Correr `APP_ENV=prod python -m app.cli authorize` con la cuenta real (token nuevo para el canal real).
5. DB nueva o restaurada según corresponda + `python scripts/check_credentials.py`.
6. **Checkpoint del usuario** antes de dejar de usar el canal dev.

### 11.5 Abrir un enlace nunca publica (ver ≠ ejecutar)

**Regla general obligatoria:** toda petición `GET` solo **muestra** información. Ninguna operación que modifique datos — publicar, eliminar (undo), aprobar, rechazar, resolver — se ejecuta jamás mediante `GET`.

Condiciones:

1. Los enlaces de aprobación incluidos en los emails no ejecutan ninguna acción que modifique estado mediante una petición `GET`.
2. Abrir un enlace, incluso desde un escáner automático de seguridad de Gmail u otro cliente de correo, nunca publica, elimina ni aprueba una respuesta.
3. La publicación requiere una **confirmación explícita del usuario** en una página de revisión.
4. La acción definitiva se ejecuta mediante **`POST`**, protegido contra CSRF cuando corresponda y con validación del token de acción (firma, expiración, un solo uso, binding a `draft_id`/`action`/`channel_id`).
5. El backend **reverifica** antes de ejecutar que la respuesta está en un estado publicable y que no fue publicada anteriormente.
6. Dobles clics, reintentos y solicitudes concurrentes **no producen publicaciones duplicadas**.
7. La misma separación entre visualizar y ejecutar aplica al **undo** y a cualquier otra operación que modifique datos.

Referenciada en las Fases 3.2, 3.3, 4.1, 4.2 y 4.3.

**Resolución (2026-12-21, aprobada por el usuario):** se adopta el flujo de 2 clics y se actualizan §1, §2, §4, §10.1, §10.2, §10.3, §11.4 y §20 (antes: el link del email publicaba directo por `GET`). `AGENTS.md` (§8, §14) y `README.md` reflejan la misma decisión.

---

## 12. Privacidad y cumplimiento

- Datos de YouTube: retención/refresco ~30 días (validar términos vigentes en Fase 0).
- Al vencer: borrar texto crudo o refrescar desde la API.
- No enviar a Gemini nombres, IDs ni datos personales de autores.
- Logs sin texto de comentarios ni tokens (solo IDs y metadatos).
- `resolved` y `rejected` se conservan como estado mínimo (sin texto) para no reprocesar.
- Backups cifrados y con retención limitada.

---

## 13. Costo cero

| Servicio | Plan | Costo |
|---|---|---|
| Oracle Compute | Always Free (2 OCPU/12 GB) | $0 |
| Oracle Object Storage | 20 GB | $0 |
| Gemini API | Free tier, sin billing | $0 |
| Gmail SMTP | Cuenta personal + App Password | $0 |
| Tailscale | Plan personal | $0 |
| SQLite | Local | $0 |
| Healthchecks.io | Free | $0 |
| Dominio | No se usa | $0 |

**Reglas duras:**
- Nunca activar billing en Google Cloud/Gemini.
- Nunca upgradear Oracle a PAYG.
- Nunca agregar APIs o servicios pagos.
- `FREE_TIER_ONLY=true`; la app no arranca si está en false.
- Kill switch (`KILL_SWITCH=true`) detiene scheduler y envíos.
- Topes diarios de IA y de emails.

---

## 14. Operación

### 14.1 Scheduler
- APScheduler cada 30–60 min.
- Lock para evitar solapamiento.
- Catch-up al arrancar.
- Botón "Revisar ahora".
- CLI: `python -m app.cli check`, `backfill --days N`, `authorize`,
  `style-bootstrap`.

### 14.2 Logs y alertas
- Logs estructurados por ciclo + tabla `runs`.
- Alerta por email si falla el ciclo, la publicación o el token OAuth.
- Healthcheck externo: ping tras cada ciclo exitoso; alerta si no late.

### 14.3 Backups
- Cada 6–12 h: `app.db`, `.env.prod` (cifrado), perfiles de estilo, config.
- Destinos: Oracle Object Storage + PC/NAS por Tailscale.
- Retención: 7 diarios + 4 semanales.
- **Restore probado** antes de considerar el sistema "en producción".
- Incluir clave Fernet y secreto HMAC; sin ellos los backups no sirven.
- Inventario de secretos, compatibilidad con la BD, procedimiento de restore y consecuencias de pérdida de claves: Fases 5.2 y 5.4.

### 14.4 Runbook de reclaim
1. Detectar caída (healthcheck).
2. Crear VM Always Free (misma home region, mismo hostname).
3. Instalar dependencias y restaurar `app.db` + `.env.prod` **del mismo backup** (§5.2).
4. Verificar permisos 600 de `.env.prod` y que la app descifra los tokens OAuth (§5.4).
5. Instalar Tailscale con el mismo hostname; limpiar nodo viejo.
6. Levantar systemd; verificar `/health`.
7. Si el token OAuth falló o no se descifra, correr `authorize`.
8. Verificar links de emails pendientes.
9. Documentar el incidente.

**Objetivo:** recuperación < 1 h, costo $0.

---

## 15. Roadmap segmentado

Cada paso se revisa **antes** de implementar: objetivo, requisitos, criterio de aceptación, riesgos y demo. No se avanza sin checkpoint. Al iniciar una fase nueva se da además la explicación de preparación (`AGENTS.md` §7, paso 0), que incluye las decisiones ya tomadas y las restricciones existentes; la implementación recién empieza con el visto bueno del usuario.

### Fase 0 — Preparación
- [ ] **0.1 Cuentas y credenciales**
  - Entregable: checklist completo (Google Cloud, Gemini, Gmail, Oracle, Tailscale).
  - Aceptación: todas las credenciales probadas en un script mínimo.
  - Faltan 2 ítems (verificado 2026-12-21): API key de YouTube Data API v3 (§19) y
    cuenta Oracle Cloud + VM + bucket + clave SSH (§19, `Fase0.1.md`). El resto de las
    credenciales ya está probado con `scripts/check_credentials.py`.
- [x] **0.2 Esqueleto del proyecto**
  - Entregable: repo, `pyproject.toml`, config, `/health`, tests base, `AGENTS.md`.
  - Aceptación: `pytest` verde y `GET /health` responde.
- [x] **0.3 Modelo de datos**
  - Entregable: modelos SQLAlchemy + creación/migración de SQLite.
  - Aceptación: tablas creadas, constraints e índices verificados.
- [x] **0.4 Separación dev/prod de la configuración**
  - Entregable: `APP_ENV` (`dev`/`prod`/`test`) elegido **desde el shell** selecciona
    `.env.dev` / `.env.prod` (en `test` no se lee ningún archivo); `APP_ENV` ausente o
    desconocido **detiene el arranque**; DB separada desde el inicio
    (`data/dev.db` para dev, `data/app.db` para prod); plantillas `.env.dev` y
    `.env.prod` listas para completar.
  - Aceptación: `pytest -q` verde con tests nuevos del selector, `ruff` limpio,
    `APP_ENV=dev` muestra `env: dev` leyendo `.env.dev`, y sin `APP_ENV` la app no arranca.
  - Riesgos: el engine de `app/db.py` se crea al importar (el selector tiene que estar
    resuelto antes); `alembic/env.py` y `scripts/check_credentials.py` deben usar el
    mismo selector; `.env` quedó obsoleto y fue **eliminado** (2026-12-21).
  - Fuera de este paso: completar valores, correr `authorize` con el canal secundario
    y migrar `data/dev.db` (eso es el paso B de la separación).

### Fase 1 — Lectura de YouTube
- [x] **1.1 OAuth**
  - Entregable: flujo OAuth, cifrado de tokens, CLI `authorize`.
  - Aceptación: lista tus comentarios con el token guardado.
- [x] **1.2 Cliente YouTube y árbol de threads**
  - Entregable: listado paginado, replies completas, árbol con profundidad.
  - Aceptación: fixtures reproducen top-level, replies y anidados.
- [x] **1.3 Filtros, dedup y watermark**
  - Entregable: exclusión de propios/respondidos/resueltos, dedup, baseline inicial.
  - Aceptación: no duplica ni reprocesa; tests con fixtures.

### Fase 2 — IA y estilo
- [x] **2.1 Wrapper Gemini**
  - Entregable: cliente, guard free tier, topes, backoff 429, métricas.
  - Aceptación: no arranca sin `FREE_TIER_ONLY=true`; respeta topes.
- [x] **2.2 Bootstrap de estilo**
  - Entregable: extracción de respuestas históricas + perfil v1.
  - Aceptación: perfil legible, editable y versionado. (Editable diferido a la
    3.3 por decisión del usuario 2026-12-22; 2.2 entrega extracción,
    generación e impresión del perfil versionado.)
- [x] **2.3 Generación**
  - Entregable: prompt, esquema JSON, few-shot, categorías.
  - Aceptación: borradores coherentes con el estilo en 10 casos de prueba.
  - Cerrado con checkpoint del usuario 2026-12-23: `app/generate.py` (prompt
    con presupuesto de caracteres, `ReplySchema`, few-shot por idioma y
    recencia, categorías con precedencia emoji-only local > modelo, spam en
    una sola llamada — decisión 2026-12-23); CLI `draft [--limit N]
    [--comment-id ID]` con un `Run` por borrador; **demo real 10/10
    categorías correctas** con perfil v1 del canal dev (8 borradores por
    `gemini-3.5-flash-lite` vía fallback, 2 emoji-only locales, 21 llamadas
    ≤ tope 50); 37 tests en `tests/test_generate.py`. Primer run en vivo
    detectó y corrigió dos fallas: perfil truncado (`AI_MAX_OUTPUT_TOKENS`
    300→500, necesita ~373) y `punctuation` dict vs str (coerción en el
    esquema).
- [x] **2.4 Feedback loop**
  - Entregable: captura de diffs, job de actualización, versionado y revert.
  - Aceptación: tras N ediciones, el perfil cambia y se puede revertir.
  - Cerrado con checkpoint del usuario 2026-12-23: `record_edit()` captura
    `text_edited` + ejemplo `edited` + `AuditLog` (decisión A1/C); 
    `refresh_profile_if_due()` recalcula con 1 llamada a las 10 ediciones o
    7 días, solo si hay ediciones nuevas desde la versión más reciente;
    `revert_profile()` reactiva la versión anterior sin llamadas (B1);
    los ejemplos `edited` van primero en el few-shot; CLI `style-refresh` y
    `style-revert`. 22 tests nuevos, suite 218 passed, `ruff` limpio.
- [x] **2.5 Prompt injection**
  - Entregable: delimitación, instrucciones defensivas, validación de esquema.
  - Aceptación: comentarios maliciosos no alteran estructura ni comportamiento.
  - Cerrado con checkpoint del usuario 2026-12-23: sanitización del comentario
    en `build_prompt()` — `<` escapado a `&lt;` (nadie cierra/abre secciones
    desde el comentario) y categorías Unicode `Cc/Cf/Co/Cs` eliminadas salvo
    `\n` (cero ancho, bidi, NUL); `ReplySchema` con topes `respuesta ≤ 1000`
    y `idioma ≤ 16` (decisión 2026-12-23); 10 tests adversariales en
    `tests/test_injection.py` (estructura, sanitización, esquema y flujo
    completo con fake); suite 228 passed, `ruff` limpio.

### Fase 3 — Email y revisión
- [x] **3.1 Gmail SMTP**
  - Entregable: mailer + plantillas HTML/texto + 1 email por comentario.
  - Aceptación: llega a Gmail con botones correctos.
  - Cerrado con checkpoint del usuario 2026-12-23 (email verificado en Gmail
    con botones correctos): `app/mailer.py` con plantillas
    Jinja2 (`email_draft.html`/`.txt`, autoescape en HTML) y `Mailer` con
    factory SMTP inyectable (STARTTLS + login, credenciales vacías → `MailError`
    antes de conectar); `send_pending_emails()` idempotente — cola por
    `drafts.emailed_at`, solo borradores cuyo comentario sigue `drafted`,
    límite `EMAIL_MAX_PER_RUN` (20) con el resto en cola, tokens
    publish/resolve firmados con `app/tokens.py` (HMAC-SHA256, payload
    `draft|action|channel|exp|nonce`, solo el hash en `approval_tokens`,
    72 h) persistidos en la **misma transacción** que el envío (un fallo SMTP
    deja el borrador en cola y sin tokens), `KILL_SWITCH` corta antes de
    conectar, `Run.emails_sent` + `AuditLog`; CLI `mail [--limit N]`;
    migración `d2d941e47bd0`. 43 tests (`test_tokens.py` + `test_mailer.py`),
    suite 285 passed, ruff limpio. **Demo real:** 1 email enviado a Gmail con
    `--limit 1` (SMTP aceptado, hashes en BD, auditoría y run completos) y
    re-ejecución → `0 emails enviados` (idempotente).
- [x] **3.2 Links y rutas de acción**
  - Entregable: tokens HMAC, publicar/editar/rechazar/resolver/undo.
  - Seguridad (§11.5): el link del email abre la página de revisión y no ejecuta nada por `GET`; toda mutación es `POST` con token de acción válido y revisión de estado.
  - Aceptación: links expiran, son de un solo uso y están auditados; un `GET` sobre cualquier link de acción no publica, elimina ni aprueba.
  - Cerrado con checkpoint del usuario 2026-12-24 (commit `f7ac7fd`): `app/routes/review.py`
    (`GET /p/{token}` solo renderiza — página de confirmación con el
    comentario, el borrador y un `textarea` para edit; página de resultado
    con el estado y el botón Deshacer — y **no escribe una sola fila**;
    `POST /p/{token}` es la única vía que muta) + `app/templates/review.html`
    (autoescape) + middleware global `Referrer-Policy: no-referrer` en
    `app/main.py`. El POST re-verifica firma → hash en BD → binding
    `draft|canal|acción` → un solo uso → **revisión de estado** (comentario
    sigue `drafted`, sin aprobación abierta) antes de consumir; consume el
    token y registra `Decision` + `AuditLog` en la misma transacción.
    Opción A: `publish` solo registra la aprobación (el comentario queda
    `drafted`) y emite el link `undo` (TTL = `UNDO_WINDOW_MINUTES`, 5 min)
    en el `Location` del 303; `resolve`/`reject` cambian el estado del
    comentario; `edit` delega en `record_edit()` (2.4) y un texto vacío
    devuelve 422 **sin** consumir el token; doble clic → 409 `ya fue usado`;
    acción inválida → 409 `no permitida` + auditoría `action_rejected` sin
    consumir el token. `sign_action` pasó de `ttl_hours` a `ttl:
    timedelta` (el undo de 5 min no cabe en horas). 23 tests
    (`tests/test_review.py`, incluye simulación de escáner: GET sobre todos
    los links no muta nada), suite 308 passed, ruff limpio. **Demo real:**
    servidor dev corriendo — GET×2 sin mutaciones, POST publish → 303 con
    undo, repost → 409, undo → 303, segundo publish tras undo → 303,
    token inválido/nunca emitido → 404.
- [x] **3.3 Panel + auth**
  - Entregable: panel, login admin, CSRF, rate limit.
  - Seguridad (§11.5): las acciones del panel (publicar, undo, rechazar, resolver) se ejecutan por `POST` con CSRF + token; las vistas `GET` solo muestran estado.
  - Aceptación: sin sesión no se accede; acciones protegidas; ningún `GET` del panel modifica datos.
  - Cerrado con checkpoint del usuario 2026-12-25 (login probado en el
    navegador; scope (a) y decisiones (a)/(a)/(a) aprobados): `app/auth.py` — password Argon2id
    (`argon2-cffi`, ya en el stack §3; hash vacío = login cerrado), sesión
    **stateless** HMAC firmada con `SESSION_SECRET` (cookie `panel_session`,
    HttpOnly + SameSite=lax + Secure solo si `BASE_URL` es https, TTL
    `SESSION_TTL_HOURS=12`) y rate limit **en memoria** por IP
    (`LOGIN_MAX_ATTEMPTS=5` / `LOGIN_LOCKOUT_MINUTES=15`, 429 incluso con la
    contraseña correcta). `app/actions.py` (REFACTOR): la máquina de
    estados compartida por links y panel — misma re-verificación de estado,
    `Decision` + `AuditLog` (actor `link` o `panel`) y opción A; `review.py`
    delega sin cambiar su comportamiento. `app/routes/panel.py`:
    `GET/POST /panel/login`, `POST /panel/logout`, `GET /panel` (pendientes
    cuyo comentario sigue `drafted`), `GET /panel/drafts/{id}` (detalle +
    historial) y 5 `POST .../publish|resolve|reject|undo|edit` con CSRF
    derivado de la sesión (`HMAC(session_secret, "csrf|"|sesión)`);
    `LoginRequired` → GET redirige a login, POST responde 403; las URLs de
    acción por `GET` responden **405**. Nuevo settings `SESSION_TTL_HOURS`
    / `LOGIN_MAX_ATTEMPTS` / `LOGIN_LOCKOUT_MINUTES`. 25 tests
    (`tests/test_panel.py`, incluye barrido GET que no muta y CSRF ajeno →
    403), suite **333 passed**, ruff limpio. **Demo real:** sin sesión →
    303 login; login malo → 401, bueno → 303 + cookie HttpOnly; lista y
    detalle OK; GET de acción → 405; POST sin CSRF → 403, con CSRF → 303
    (`Decision publish` actor `panel`), repetido → 409; undo → 303; logout →
    cookie borrada. Nota: `uv sync` sin `--extra dev` desinstala
    pytest/ruff/httpx (usar `uv sync --extra dev`).
- [x] **3.3b Editor de perfil de estilo**
  - Entregable (diferido desde 2.2, §10.4): ver el perfil activo y su
    historial en el panel, editarlo, revertir a la versión anterior y
    recalcular con IA.
  - Aceptación: sin sesión no se accede; ningún `GET` muta; la edición crea
    una versión nueva sin pisar la activa; idéntico → 409; toda acción queda
    auditada; cada recálculo gasta como mucho 1 llamada y solo con botón.
  - Demo 2026-12-26 (checkpoint pendiente): `app/style.py` —
    `save_manual_profile` (valida el JSON contra `StyleProfileSchema`,
    idéntico → `ProfileUnchangedError` sin crear versión, vN+1
    `source=MANUAL` + auditoría `style_edit`), `recalculate_profile(forced=)`
    (`style_recalculate`) y `revert_profile` ahora audita `style_revert`;
    `app/routes/panel.py` — `GET /panel/style` (vista, historial, editor) y 4
    `POST` (`edit|revert|refresh|force-refresh`) con sesión + CSRF, `?notice=`
    solo con mensajes whitelist (nunca se refleja el query), errores → 409
    (idéntico / sin versión previa), 422 (JSON inválido / esquema / ejemplos
    insuficientes), 502 (Gemini sin respuesta, sin volcar detalles upstream)
    y 503 (topes); REFACTOR: `_fields_of` unifica el parseo de body.
    `app/templates/panel_style.html` (nuevo): textarea JSON + contador y
    vista previa en vivo con `textContent` (§11.3), link desde `panel.html`.
    **Hallazgos corregidos con aprobación:** `AI_MAX_OUTPUT_TOKENS` 500→2048
    y `thinking_budget=0` en `GeminiGenerator` para todos los modelos salvo
    `*-lite` (lo rechaza con 400 y no piensa): el thinking compartía el tope
    de salida y truncaba el JSON (`finish_reason=MAX_TOKENS`, 478 y ~1900
    tokens de thinking observados el 2026-12-26). 21 tests nuevos
    (`tests/test_panel_style.py`) + 2 en `tests/test_ai.py`; suite en verde,
    ruff limpio. **Demo real (canal dev):** sin sesión → 303 login; vista con
    contador/preview/editor; edit idéntico → 409 sin versión; edit → v2;
    revert → v1; refresh sin ediciones → aviso `no_edits` sin llamada;
    force-refresh → v3 con 1 llamada real; GETs de acción → 405; presupuesto
    7/50 el día de la demo.
- [ ] **3.4 Tailscale Serve**
  - Entregable: acceso privado desde PC y celular.
  - Aceptación: link de email funciona desde el teléfono en la tailnet.

### Fase 4 — Publicación
- [ ] **4.1 `comments.insert`**
  - Requisitos previos: `SCOPES` ya es `youtube.force-ssl` (autorizado contra el canal dev, §11.4); verificar que `authorize` corrió con la cuenta dev y agregar `comments.insert` al allowlist de `app/youtube_guard.py` (checkpoint aprobado).
  - Entregable: publicación, idempotencia, manejo de errores.
  - Seguridad (§11.5): `comments.insert` solo después de confirmación explícita del usuario en la página de revisión, vía `POST`; el backend reverifica que el borrador está en estado publicable y que no se publicó antes.
  - Aceptación: responde correctamente; no duplica; un `GET` (p. ej. escáner de Gmail) nunca dispara `comments.insert`, y dobles clics, reintentos o concurrencia no producen duplicados.
- [ ] **4.2 Estados, auditoría y undo**
  - `comments.delete` se agrega al allowlist SOLO para el undo de 5 min de un comentario propio, confirmado por el dueño; ningún otro borrado es posible (PLAN §11.4).
  - Seguridad (§11.5): el undo aplica ver ≠ ejecutar: la página de resultado solo muestra el estado y ofrece el botón; `comments.delete` se ejecuta solo por `POST` con token de acción válido dentro de la ventana de 5 min, con reverificación de estado.
  - Entregable: transiciones, `comments.delete`, auditoría, reintentos limitados.
  - Aceptación: undo en < 5 min revierte y audita; `tests/test_youtube_guard.py` actualizado y en verde; un `GET` nunca ejecuta `comments.delete`.
- [ ] **4.3 E2E y abuso**
  - Entregable: prueba completa + casos de token inválido, doble clic, spam.
  - Seguridad (§11.5): el E2E incluye la apertura de todos los links por `GET` (simulando un escáner de Gmail), dobles clic y solicitudes concurrentes.
  - Aceptación: ciclo completo sin efectos colaterales; el `GET` del escáner no publica, elimina ni aprueba, y no hay publicaciones duplicadas.

### Fase 5 — Operación
- [ ] **5.1 Scheduler y catch-up**
  - Entregable: APScheduler, lock, catch-up, botón manual.
  - Aceptación: corre solo y no se solapa.
- [ ] **5.2 systemd, logs y backups**
  - Entregable: servicio, logs, alertas, backups a dos destinos (BD **y** secretos).
  - Inventario de secretos (§14.3): todo lo indispensable para que el servicio vuelva a funcionar tras un restore vive en `.env.prod` (permisos 600): `FERNET_KEY` (descifra los tokens OAuth cifrados de la BD), `HMAC_SECRET` (valida los tokens de acción firmados), `SESSION_SECRET`, `ADMIN_PASSWORD_HASH` (Fase 3.3), `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET`, `YOUTUBE_API_KEY`, `GEMINI_API_KEY`, `GMAIL_USER`/`GMAIL_APP_PASSWORD`, `YOUTUBE_CHANNEL_ID` y la configuración de topes/intervalos de `app/config.py`. Hoy `.env.prod` está vacío a propósito (§21); el inventario aplica cuando se complete al final.
  - Almacenamiento: `.env.prod` viaja cifrado en cada backup junto a `app.db` (§14.3). Los valores de estos secretos jamás se escriben en `PLAN.md`, logs, tickets ni destinos sin cifrar.
  - Compatibilidad BD ↔ secretos: `app.db` y `.env.prod` se respaldan en la **misma corrida** y se restauran siempre como par; una BD sin sus claves correspondientes no es un restore válido, porque los tokens OAuth solo se descifran con la `FERNET_KEY` con la que se guardaron.
  - **Pendiente de decisión:** mecanismo de cifrado de los backups y dónde vive su clave; política de rotación de `FERNET_KEY` (si rota, los backups antiguos de la BD quedan irrecuperables); cómo verificar en un restore que el par BD + secretos es de la misma generación.
  - Aceptación: sobrevive reinicios y se restaura en prueba; la prueba de restore cubre el par BD + secretos con la verificación de descifrado (§5.4).
- [ ] **5.3 Guard de costo y retención**
  - Entregable: kill switch, topes, limpieza/refresco 30 días.
  - Aceptación: simulación de exceso detiene llamadas; limpieza funciona.
- [ ] **5.4 Runbook y cierre**
  - Entregable: documentación operativa, restore probado (BD + secretos), revisión final.
  - Procedimiento de recuperación (§14.4): el runbook documenta el restore de `app.db` + `.env.prod` desde el mismo backup, la verificación de permisos 600 y el arranque de la app antes de dar el servicio por recuperado.
  - Prueba de restauración: después de recuperar BD y secretos, comprobar que la app **descifra los tokens OAuth** de la BD restaurada, que el login del panel funciona y que se validan tokens de acción. Verificación local, sin llamadas reales a YouTube/Gemini en tests automatizados; la comprobación completa puede ser manual con `scripts/check_credentials.py` (§5). Sin esta verificación, el restore no cuenta como probado.
  - Pérdida de claves — qué queda irrecuperable (documentar en el runbook):
    - `FERNET_KEY`: los tokens OAuth cifrados de esa BD no se pueden descifrar → la funcionalidad se recupera corriendo `authorize` (§14.4 paso 7); borradores, decisiones y perfiles de estilo (texto plano) no se afectan.
    - `HMAC_SECRET`: los links de acción firmados dejan de ser válidos → los emails pendientes (72 h) quedan inutilizados.
    - `SESSION_SECRET`: caducan las sesiones abiertas del panel → re-login.
    - `ADMIN_PASSWORD_HASH`: no hay acceso al panel → regenerarlo desde `ADMIN_PASSWORD` (procedimiento a definir en la Fase 3.3).
    - Secretos de terceros (`GEMINI_API_KEY`, `YOUTUBE_API_KEY`, `GMAIL_APP_PASSWORD`, `GOOGLE_CLIENT_SECRET`): se regeneran en sus consolas; sin pérdida de datos, solo funcionalidad hasta reponerlos.
    - Clave de cifrado de los backups: todos los backups cifrados con ella quedan inutilizables (pérdida total de lo respaldado) — mecanismo y rotación pendientes de decisión (§5.2).
  - Aceptación: otra persona podría operarlo siguiendo el runbook; el restore probado incluye la verificación de descifrado de tokens OAuth.

---

## 16. Criterios de aceptación globales

- Ninguna publicación sin acción humana.
- Abrir un enlace (`GET`) nunca publica, elimina ni aprueba; toda mutación exige `POST` con confirmación explícita (§11.5).
- Cero escrituras en YouTube fuera de `comments.insert` (aprobación humana) y del undo de comentarios propios; el guard lo hace estructural y sus tests lo fijan.
- Ningún gasto: sin billing, sin upgrade, sin APIs pagas.
- Cero duplicados de respuesta.
- Detección correcta de ya respondidos (YouTube y servicio).
- `resolved` no vuelve a aparecer.
- Estilo reconocible en los borradores (evaluación humana).
- Links seguros, de un solo uso y con expiración.
- Backups restaurables: BD + secretos como par, verificado con descifrado de tokens OAuth (Fases 5.2 y 5.4).
- Recuperación < 1 h ante reclaim.
- Logs y auditoría completos.

---

## 17. Riesgos y mitigaciones

| Riesgo | Impacto | Mitigación |
|---|---|---|
| Reclaim de Oracle | Corte y pérdida de datos | Backups 2 destinos + runbook + healthcheck |
| Refresh token OAuth | Sin publicación | App publicada no verificada; plan B reauth semanal |
| Cuota de YouTube | Sin respuestas | Presupuesto; ~190/día; alertas |
| Gemini 429 / cuota | Sin borradores | Topes, backoff, cola; reintento al día siguiente |
| Prompt injection | Borrador malo | Delimitación, sin tools, aprobación humana |
| Duplicados | Mala experiencia | `comment_id` único + chequeo de replies |
| Link de email actuado por escáner | Publicación accidental | Tailscale privado + token + `GET` nunca muta (§11.5) + undo |
| Gmail App Password | Sin emails | 2FA + verificación en Fase 0 |
| Estilo pobre al inicio | Respuestas genéricas | Bootstrap + ediciones + perfil versionado |
| Fuga de secretos | Abuso | `.env.dev`/`.env.prod` 600, cifrado, rotación, logs redactados |

---

## 18. Supuestos

- El canal recibe 1–2 comentarios/día; margen de diseño hasta 50/día.
- El youtuber tiene respuestas históricas suficientes; si no, se cargan ejemplos.
- Se puede publicar la app OAuth como no verificada; si no, plan B.
- Hay capacidad ARM disponible en Oracle (o se reintenta).
- Tailscale está instalado en PC y celular.
- Gmail tiene 2FA activo.
- No se necesita multi-canal en el corto plazo.
- El contenido de los comentarios es público y no sensible.

---

## 19. Checklist de credenciales (Fase 0.1)

- [x] Cuenta Google con 2FA y acceso de dueño al canal.
- [x] Proyecto en Google Cloud.
- [x] YouTube Data API v3 habilitada.
- [x] OAuth consent screen External (app en **Testing** → plan B: reauth semanal).
- [x] OAuth client tipo Web con redirect `http://localhost:8000/auth/callback` (y el de Tailscale si aplica).
- [x] Client ID + Client Secret.
- [x] API key de Gemini (AI Studio, sin billing) — probada con `gemini-3.5-flash`.
- [x] API key de YouTube Data API v3 (restringida a esa API) para lecturas sin OAuth → creada y cargada en `.env.dev`; verificada 2026-12-21 con `scripts/check_credentials.py` (leyó 1 comment thread) y usada por `cli authorize`.
- [x] Gmail App Password (16 caracteres) — probada con login SMTP.
- [ ] Cuenta Oracle Cloud + VM Always Free + clave SSH + bucket Object Storage → **pendiente**.
- [ ] Cuenta Tailscale + instalación en VM, PC y celular → PC y celular listos; VM en Fase 5.
- [x] Secretos generados: `FERNET_KEY`, `HMAC_SECRET`, `SESSION_SECRET`, `ADMIN_PASSWORD` (`.env.dev`, permisos 600).
- [ ] `ADMIN_PASSWORD_HASH` (Argon2) → **no existe todavía**: se genera en la **Fase 3.3** junto al login del panel (verificado 2026-12-21: clave vacía en `.env.dev`; no hay código que lo genere ni lo verifique — `app/config.py` solo lo declara).

---

## 20. Registro de decisiones

| Fecha | Decisión |
|---|---|
| 2026-12-10 | Stack Python + FastAPI |
| 2026-12-10 | Gemini free tier, sin billing |
| 2026-12-10 | Gmail SMTP |
| 2026-12-10 | Email + panel; 1 email por comentario |
| 2026-12-10 | Oracle Always Free en lugar de local |
| 2026-12-10 | Tailscale Serve (privado, gratis) |
| 2026-12-10 | Admin único + red; sin registro de usuarios |
| 2026-12-10 | Estilo desde historial + auto-versionado |
| 2026-12-21 | Publicar en 2 clics + deshacer 5 min: el link del email abre la página de revisión y solo un `POST` confirmado publica (§11.5) |
| 2026-12-10 | Top-level + respuestas dirigidas al youtuber |
| 2026-12-10 | Todos los comentarios generan email; spam con IA corta; emoji-only local |
| 2026-12-10 | Sin sugerencia de "no responder"; el humano decide |
| 2026-12-10 | Aceptar reclaim + backups en dos destinos + runbook |
| 2026-12-10 | Crear `PLAN.md` + `AGENTS.md`; skills por fase |
| 2026-12-11 | Alembic con `render_as_batch` para migraciones SQLite + test de paridad modelo↔migración |
| 2026-12-11 | Repo Git local; commits/push solo con aprobación |
| 2026-12-11 | Timestamps naive UTC centralizados en `app/clock.py` |
| 2026-12-11 | FK hacia claves naturales (`comment_id`, `video_id`, `channel_id`) en vez de ids internos |
| 2026-12-12 | `YouTubeClient` con servicio inyectado (tests con fixtures JSON, cero red); replies completas vía `comments.list` porque `snippet.replies` viene parcial |
| 2026-12-12 | Alcance de replies resuelto: entre terceros → `ignored` (prevalece §3 Alcance sobre invariante 9); baseline guarda el historial completo como `ignored` |
| 2026-12-12 | Watermark una sola vez (baseline al más reciente) y nunca avanza; el dedup por `comment_id` evita reprocesar; una fila `new` baja a `ignored` si el youtuber responde a mano después |
| 2026-12-15 | `GEMINI_MODEL` → `gemini-3.5-flash` (`gemini-2.0-flash` ya no está disponible para usuarios nuevos); verificación manual de credenciales en `scripts/check_credentials.py` (1 llamada Gemini + login SMTP, sin envíos) |
| 2026-12-17 | Flujo OAuth con `google-auth-oauthlib` + PKCE y `prompt=consent` (plan B: reauth semanal); servidor de callback propio porque `run_local_server` no permite el path `/auth/callback` registrado |
| 2026-12-17 | `redirect_uri` → `http://127.0.0.1:8000/auth/callback`: Windows resuelve `localhost` → `::1` y el callback solo escucha IPv4 (`127.0.0.1`); forwarding WSL2 verificado con `curl.exe` y Chrome headless de Windows |
| 2026-12-17 | Scope `youtube.readonly` hasta la Fase 4 (token sin poder de escritura durante todo el desarrollo); `force-ssl` recién en Fase 4 con re-autorización |
| 2026-12-17 | Guard de allowlist `app/youtube_guard.py`: la app jamás toca videos, canales ni comentarios ajenos; único borrado posible = undo de 5 min de un comentario propio con confirmación del dueño (PLAN §11.4) |
| 2026-12-18 | `youtube.readonly` no sirve para leer comentarios (403 `insufficientPermissions`: `commentThreads.list`/`comments.list` exigen `force-ssl` con OAuth). Lecturas por API key hasta Fase 4: no existe credencial escribible durante el desarrollo y se elimina la re-auth semanal hasta Fase 4 |
| 2026-12-20 | Desarrollo y testing contra un **segundo canal de YouTube** (cuenta dev): token `force-ssl` (leer y responder) autorizado solo contra el canal dev; lecturas por API key; el canal real se conecta recién al final con `YOUTUBE_CHANNEL_ID` + re-auth + checkpoint. DB del canal real respaldada como `data/app.db.bak-canal-real` |
| 2026-12-21 | Separación dev/prod (paso 0.4): `APP_ENV` (`dev`/`prod`/`test`) se exporta **en el shell** y selecciona `.env.dev` / `.env.prod` (en `test` no se lee ningún archivo); `APP_ENV` ausente o desconocido **detiene el arranque** (`app/config.ConfigError`); DB separada desde el inicio (`data/dev.db` para dev, `data/app.db` para prod); `.env` queda obsoleto |
| 2026-12-22 | Concurrencia SQLite (1.3, incs. 1–4, TDD): dedup y watermark atómicos con replay acotado por restricción identificada en el mensaje y validada contra el esquema (`EXPECTED_INGEST_CONFLICTS`); watermark con UPDATE condicional que nunca retrocede; `replay_on_lock()` ante `SQLITE_BUSY`/`SQLITE_LOCKED` detectados por `sqlite_errorcode` del driver (3 intentos, delay 0.2 s; como un `commit()` fallido envenena la sesión —`PendingRollbackError`— se hace rollback y se repite la operación local entera, nunca el commit y nunca llamadas a YouTube/Gemini/SMTP); `get_db()` con rollback explícito en el camino de excepción (incluye `GeneratorExit`) y `close()` siempre |
| 2026-12-22 | Wrapper Gemini (2.1, decisiones 1A/2A aprobadas): guard `FREE_TIER_ONLY` en el lifespan de FastAPI (la app no arranca en false); topes diarios derivados de `SUM(runs.ai_calls)` del día UTC y tope por ciclo desde `run.ai_calls`; contador de intentos con `commit` propio antes de cada llamada (sobrevive el rollback del caller; nunca se subestima gasto); 1 reintento ante 429 con `AI_BACKOFF_SECONDS=2.0` re-chequeando topes antes de cada intento; `GeminiGenerator` adapta `google-genai` (`APIError.code` → `GeneratorError.status_code`), modelo siempre desde settings sin fallback |
| 2026-12-22 | Bootstrap de estilo (2.2; decisiones del usuario 2026-12-22): ejemplos extraídos de `comments` — solo replies propias, más recientes primero, tope `STYLE_BOOTSTRAP_MAX_EXAMPLES=200`, idempotente (opción A); edición del perfil diferida al panel de la 3.3 (opción B); mínimo `MIN_STYLE_EXAMPLES=10` o error claro (§8.1); perfil v1 con prompt fijo §8.2, JSON validado con Pydantic y guardado versionado (regenerar crea v2 y desactiva v1 en la misma transacción); la llamada va por `AIClient` con su propio `Run` (cuenta en los topes); comando `python -m app.cli style-bootstrap` |
| 2026-12-22 | Metodología de aprendizaje (aprobada por el usuario): explicación de preparación antes de cada fase nueva (con decisiones ya tomadas y restricciones; no reabrirlas sin justificación), decisiones técnicas importantes clasificadas como ya documentadas / pendientes / nuevas con aprobación antes de implementar, y registro de conceptos en `docs/aprendizaje.md` (`AGENTS.md` §7) |
| 2026-12-23 | Feedback loop (2.4; decisiones A1/B1/C aprobadas): `record_edit()` en `app/style.py` (función de servicio llamada luego por el panel de la 3.3; guarda `text_edited` + `style_examples.source=edited` + `AuditLog`, rechaza edits vacíos o sin cambios); refresh con 1 llamada al llegar a 10 ediciones o 7 días (`STYLE_REFRESH_EDITS`/`STYLE_REFRESH_DAYS`), **solo si hay ediciones nuevas desde la versión más reciente** —medir desde la versión activa re-contaría las ediciones ya aprendidas tras un revert y oscilaría—; `source=EDITS` en la versión nueva; revert = reactivar la versión anterior (B1, cero llamadas); ejemplos `edited` con prioridad en el few-shot; CLI `style-refresh` y `style-revert` |
| 2026-12-23 | Prompt injection (2.5; decisiones 1 y 2 aprobadas): sanitización del comentario en `build_prompt()` — escapar `<` como `&lt;` (neutraliza cualquier etiqueta con la que el comentario intente abrir/cerrar secciones) y eliminar categorías Unicode `Cc/Cf/Co/Cs` salvo `\n` (caracteres de control, cero ancho y bidi), antes del truncado para que el presupuesto mida el texto saneado; `ReplySchema` con topes `respuesta ≤ 1000` y `idioma ≤ 16` como red delante de un modelo manipulado; demo de aceptación de 2.3 diferida por saturación de Gemini (503/timeout) |
| 2026-12-23 | Cadena de modelos free-tier (2.3, decisión del usuario: "fallback + demo", Flash primero y Lite de respaldo): `GEMINI_MODELS` (lista ordenada, formato comma-separated en `.env` vía `NoDecode` + validador; vacío = error al arrancar) reemplaza a `GEMINI_MODEL`; `AIClient` recorre la cadena — 429 reintenta una vez en el mismo modelo (§7.2) y luego pasa al siguiente, cualquier otro error pasa al siguiente de una; **cada intento se contabiliza antes de llamarse** (topes diario/ciclo siguen cortando el fallback); `GenerationResult.model` y `Draft.model` guardan el modelo que respondió; `check_credentials.py` prueba la cadena entera; solo modelos free (billing nunca se activa → un id de pago respondería 403, §13) |
| 2026-12-23 | Primer run real de 2.3 (hallazgos corregidos con aprobación): `AI_MAX_OUTPUT_TOKENS` 300→500 porque el perfil de estilo mide ~373 tokens y con 300 se truncaba (`finish_reason=MAX_TOKENS`, JSON roto); `StyleProfileSchema.punctuation` acepta dict y lo coerciona a texto (`"; ".join`) porque el modelo real devuelve estructura donde el prompt pide "rasgos de puntuación"; la demo corrió después: 10/10 categorías, perfil v1 activo |
| 2026-12-23 | Email y links (3.1): cola de emails por `drafts.emailed_at` —1 email por comentario, se desencola en la **misma transacción** que sus tokens y su auditoría (fallo SMTP → borrador sigue en cola, sin tokens huérfanos); `app/tokens.py` se construyó en 3.1 porque los botones exigen links firmados (3.2 solo agrega las rutas): payload `draft\|action\|channel\|exp\|nonce` firmado con HMAC-SHA256 y únicamente su SHA-256 guardado en `approval_tokens`; SMTP con factory inyectable (`SMTP_HOST`/`SMTP_PORT`, default smtp.gmail.com:587) y settings `TOKEN_TTL_HOURS=72` / `EMAIL_MAX_PER_RUN=20` |
| 2026-12-23 | Rutas de acción (3.2): `sign_action` usa `ttl: timedelta` en vez de `ttl_hours` (el link de undo dura `UNDO_WINDOW_MINUTES`=5 y no cabe en horas); el undo se emite en el `Location` del 303 de publish con `?undo=` (solo su hash queda en `approval_tokens`); el `POST` parsea el body con `parse_qs` a mano para no sumar la dependencia `python-multipart`; `rate limit`/CSRF del panel quedan para 3.3; publicación real (`comments.insert`) queda plugueable para la Fase 4 detrás de la misma `Decision` (opción A) |
| 2026-12-24 | Panel + auth (3.3; scope y decisiones (a)/(a)/(a) aprobados): sesión **stateless** HMAC (`SESSION_SECRET`, cookie HttpOnly/SameSite=lax/Secure solo bajo https, `SESSION_TTL_HOURS=12`) en vez de tabla de sesiones; rate limit **en memoria** por IP (`LOGIN_MAX_ATTEMPTS`/`LOGIN_LOCKOUT_MINUTES`, 429 con cualquier contraseña dentro de la ventana); `argon2-cffi` agregado a `pyproject.toml` (ya estaba en el stack §3, solo faltaba declararlo); la máquina de estados se extrajo a `app/actions.py` compartida por links y panel (actor `link`/`panel` en la auditoría); CSRF = `HMAC(session_secret, "csrf"|sesión)` validado en todo `POST`; editor de estilo en el panel diferido a 3.3b |
| 2026-12-26 | Editor de estilo en el panel (3.3b; opciones aprobadas por el usuario): textarea JSON + contador y vista previa en vivo (vanilla JS, solo `textContent`); guardado idéntico → **409 sin versión nueva**; **dos** botones de recálculo (`refresh` con `refresh_profile_if_due` → aviso `no_edits` si no hubo ediciones y 0 llamadas, y `force-refresh` que siempre rebuilda como `source=MANUAL`); `?notice=` solo con mensajes whitelist; auditorías `style_edit`/`style_revert`/`style_recalculate`; errores mapeados 409/422/502 (Gemini sin respuesta, sin volcar upstream)/503. Hallazgos corregidos con aprobación en la misma demo: `AI_MAX_OUTPUT_TOKENS` **500→2048** y **`thinking_budget=0`** en `GeminiGenerator` salvo modelos `*-lite` (los rechaza con 400 y no piensa): el thinking compartía el tope de salida y truncaba el JSON del perfil (`finish_reason=MAX_TOKENS`; 478 y ~1900 tokens de thinking observados) |

---

## 21. Próximo paso

**Estado del roadmap al 2026-12-23** (verificado con `git log`, `pytest` y revisión de archivos):

- **Cerradas:** 0.2, 0.3, 0.4 (+ paso B), 1.1, 1.2, 1.3 (commits `c7b4287`,
  `cdf8bfa`, `a36b6ed` y `142c78c`), 2.1 (`1c0d8b9`), 2.2 (`b6cb4d0`),
  2.3 (demo 10/10), 2.4, 2.5, **3.1** (demo de email real), **3.2**
  (demo de links) y **3.3** (login + acciones, probado en el navegador) —
  2.3/2.4/2.5/3.1 con checkpoint el 2026-12-23, 3.2 el 2026-12-24 y 3.3 el
  2026-12-25; 3.1+3.2 en `f7ac7fd`, 3.3 en un commit propio (2026-12-25).
  **3.3b** (editor de estilo, demo 2026-12-26, commit `ee378a3`, checkpoint
  pendiente).
- **Abiertas:** 0.1 (cuenta Oracle Cloud), 3 (3.4 Tailscale Serve), 4 y 5.

**Pendientes de las fases ya cerradas:**
- 0.1: cuenta Oracle Cloud + VM + bucket + clave SSH (§19). La API key de
  YouTube ya está creada y verificada (2026-12-21).
- 0.4 cerrado el 2026-12-21: `.env.dev` completo (salvo `ADMIN_PASSWORD_HASH`,
  Fase 3.3), `data/dev.db` migrada, `check_credentials.py` en verde para
  YouTube API key, Gmail y **Gemini (verificado 2026-12-23 tras la caída
  503/timeout; ahora con cadena de modelos)**,
  `authorize` completado contra el canal dev
  (`UCSskora…`, distinto del real) y **`.env` eliminado**.
  `.env.prod` sigue vacío a propósito: se completa recién al final (§11.4).
  Docs actualizadas al cambio `.env` → `.env.dev`/`.env.prod`: `README.md`,
  `AGENTS.md`, `Fase0.1.md` y `PLAN.md` (§13, §11.4, §14.3, §18, tabla de riesgos).
- 1.3: cerrado el 2026-12-22 en cuatro incrementos con TDD — 28 tests
  (`tests/test_concurrency.py` 13 + `tests/test_db.py` 15), suite en 126 passed
  y `ruff` limpio: escrituras concurrentes, dedup con replay acotado solo para
  las restricciones de `EXPECTED_INGEST_CONFLICTS` validadas contra el esquema,
  watermark con UPDATE condicional que nunca retrocede, replay acotado ante
  `SQLITE_BUSY` (`app/db.replay_on_lock`, identificado por `sqlite_errorcode`)
  y `get_db()` con rollback explícito en el camino de excepción. Commits:
  `142c78c` (incs. 1–2) y `32dc74b` (incs. 3–4).
- 1.x: comandos `python -m app.cli check` y `backfill --days N` documentados en
  §14.1 y `AGENTS.md §5` todavía no existen en `app/cli.py`.
- Repo: todo pusheado a `origin/main` (2026-12-23): cierres de las fases 0.4,
  1.3, 2.1 (`1c0d8b9`) y 2.2 (`b6cb4d0`).

**Siguiente paso:** **3.4 — Tailscale Serve** para cerrar la Fase 3
(3.3b quedó demostrado el 2026-12-26, a la espera de checkpoint).

Checkpoints recibidos: 2.3, 2.4, 2.5 y 3.1 el 2026-12-23; 3.2 el
2026-12-24; **3.3 el 2026-12-25** (login probado en el navegador). 3.1+3.2
commiteados en `f7ac7fd` y 3.3 en un commit propio; ambos pusheados a
`origin/main` (2026-12-25). **3.3b demostrado el 2026-12-26 y commiteado
en `ee378a3` (pusheado junto con los pendientes; checkpoint pendiente).**
La evaluación
humana de estilo de los 10 borradores quedó cubierta por el checkpoint de
2.3. La preparación de la Fase 3 (§7.0) se
hizo el mismo día con la aprobación de la opción A.

**Regla vigente:** no se avanza de fase sin checkpoint; el código de negocio de
publicación recién empieza en la Fase 4 y exige extender el allowlist con aprobación (§11.4).
