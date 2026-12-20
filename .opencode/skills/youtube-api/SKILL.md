# Skill: YouTube Data API

## Propósito

Guía para implementar el cliente YouTube de este proyecto (Fase 1): paginación,
cuota, árbol de replies y detección de "ya respondido".

## Reglas del proyecto

- **Nunca llamar la API real desde tests.** `YouTubeClient` recibe el `service`
  inyectado; los tests usan `tests/fakes/youtube.py` + fixtures JSON en
  `tests/fixtures/youtube/`.
- Lectura: API key (`YOUTUBE_API_KEY`) vía `app.youtube.build_service` — no
  puede escribir y no usa OAuth. Token OAuth `force-ssl` (leer y responder)
  autorizado **solo contra el canal de desarrollo** hasta la Fase final; el
  cambio de cuenta es `YOUTUBE_CHANNEL_ID` + re-auth + checkpoint
  (PLAN §7.1, §11.4). `youtube.readonly` NO sirve para leer comentarios
  (403 `insufficientPermissions`).
- **Guard obligatorio:** todo `service` pasa por `app/youtube_guard.py`
  (allowlist). Solo `commentThreads.list` y `comments.list`; `videos.*`,
  `channels.*`, `commentThreads.modify`, `comments.delete`, etc. lanzan
  `YouTubeGuardError`. La Fase 4 solo puede agregar `comments.insert` y
  `comments.delete` (undo propio, confirmado por el dueño), con checkpoint.
  Tests: `tests/test_youtube_guard.py`.
- Un solo canal: `channel_id` desde config (`YOUTUBE_CHANNEL_ID`).
- Cuota: `commentThreads.list` y `comments.list` = 1 unidad por página;
  `comments.insert`/`comments.delete` = 50. Presupuesto ~190 respuestas/día (PLAN §7.1).
- `google-api-python-client` en `pyproject.toml`; el factory con credenciales
  reales se conecta en la Fase 1.1.

## Paginación

- `commentThreads.list` con `allThreadsRelatedToChannelId`, `part=snippet,replies`,
  `order=time`, `maxResults=100`, y `pageToken` hasta que no haya `nextPageToken`.
  Omitir `pageToken` en la primera llamada.
- `comments.list` con `parentId`, `part=snippet`, `maxResults=100`, paginado igual.
- Respuesta sin `items` (cero resultados) → lista vacía (`.get("items", [])`).

## Árbol de replies

- `thread.id == topLevelComment.id`.
- **No confiar en `snippet.replies`**: viene incompleto; traer SIEMPRE con
  `comments.list?parentId=`.
- Replies recursivos: cada reply puede tener hijos (`parentId` = id del reply) →
  profundidad 2+.
- `depth`: top-level = 0; hijo = padre + 1. `thread_id` compartido por todo el thread.
- Guard `seen` por `comment_id`: sin duplicados y sin ciclos.

## Parseo

- `textOriginal` (nunca `textDisplay`, trae HTML).
- `publishedAt` RFC3339 → datetime **naive UTC** (convención de `app/clock.py`).
- `authorChannelId.value` puede faltar (cuentas eliminadas) → `""`.
- Campos esenciales ausentes (`id`, `textOriginal`, `publishedAt`) → `KeyError`
  explícito; el pipeline decide el manejo por comentario.

## Detección de ya respondido (Fase 1.3)

- YouTube: reply del youtuber (`author_channel_id == channel_id`) en el thread.
- Servicio: estado `published`/`resolved` en DB.
- Dedup: `comment_id` UNIQUE en `comments`.
- Watermark: la primera ejecución fija la marca; historial solo con `backfill`.

## Errores comunes

- Usar `snippet.replies` → replies incompletos → falsos "sin responder".
- Mandar `pageToken` vacío en la primera llamada.
- Pasar `textDisplay` al modelo/IA → HTML y datos inesperados.
- Llamar la API real en tests → viola invariantes del proyecto.
