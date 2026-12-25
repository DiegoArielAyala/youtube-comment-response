# AGENTS.md — YouTube Comment Responder

Instrucciones permanentes para agentes que trabajen en este proyecto.  
**Leer `PLAN.md` antes de cualquier cambio.**

---

## 1. Propósito

App local/cloud en Python que detecta comentarios nuevos en **un canal de YouTube**, genera borradores con **Gemini free tier** imitando el estilo del youtuber, y los envía por email para **aprobación humana** (publicar, editar o no responder).

Corre 24/7 en **Oracle Cloud Always Free**, con panel privado por **Tailscale Serve** y costo **$0**.

---

## 2. Invariantes (no negociables)

1. **Nada se publica sin acción humana explícita.** Ningún job, scheduler, reintento o script publica. Solo un link firmado accionado por el humano (o el panel autenticado) puede publicar.
2. **Costo cero.** Nunca activar billing en Google Cloud/Gemini, nunca upgradear Oracle a PAYG, nunca agregar APIs o servicios pagos. `FREE_TIER_ONLY=true` es obligatorio.
3. **Un solo canal.** No construir multi-tenant ahora. Mantener `channel_id` en todas las tablas para una futura expansión.
4. **La IA no es un servicio público.** No crear endpoints que acepten prompts arbitrarios. Solo `generar_respuesta(comentario, contexto, estilo)` con prompt fijo del servidor.
5. **Secretos fuera del repo y de los logs.** Tokens OAuth cifrados con Fernet; `.env.dev`/`.env.prod` con permisos 600; redactar en logs.
6. **Aprobación humana + `resolved` permanente.** Un comentario marcado como "no responder" no vuelve a aparecer hasta reapertura manual.
7. **Retención de datos de YouTube ~30 días.** Implementar limpieza/refresco; validar términos vigentes.
8. **Mismo idioma y fidelidad al estilo.** Nunca inventar un tono que el youtuber no usa.
9. **Todos los comentarios nuevos de terceros generan email**, incluidos spam y emoji-only. Excluir propios, ya respondidos y resueltos.
10. **Backup antes de cambios destructivos.** Restore probado antes de considerar producción.
11. **Canal de desarrollo; aislamiento por cuenta.** Ni el agente ni la app pueden editar/eliminar videos ni moderar/borrar comentarios ajenos, en ninguna fase. Todo el desarrollo y testing corre contra el **canal de desarrollo** (`YOUTUBE_CHANNEL_ID` = canal dev); el canal real solo se conecta al final del proyecto: cambiar `YOUTUBE_CHANNEL_ID`, re-autorizar con la cuenta real y obtener checkpoint del usuario. Las lecturas usan una API key (`YOUTUBE_API_KEY`, no puede escribir) y el token OAuth es `youtube.force-ssl` (leer y responder) contra el canal dev.Únicas escrituras posibles (solo desde la Fase 4): `comments.insert` con aprobación humana y `comments.delete` únicamente como undo de 5 min de un comentario publicado por este servicio, confirmado por el dueño del canal. Todo servicio de YouTube pasa por `app/youtube_guard.py`; extender el allowlist exige checkpoint (PLAN §11.4).

---

## 3. Stack

- Python 3.11+
- FastAPI + Uvicorn
- SQLAlchemy 2.0 + SQLite
- Pydantic Settings
- Jinja2 (panel y emails)
- APScheduler
- `google-api-python-client` + `google-auth-oauthlib`
- `google-genai`
- `cryptography` (Fernet), `argon2-cffi`
- `pytest`, `ruff`
- Frontend mínimo: HTML + CSS + JS vanilla (sin build step)

---

## 4. Estructura prevista

```
youtube-comment-response/
├── PLAN.md
├── AGENTS.md
├── app/
│   ├── main.py
│   ├── config.py
│   ├── db.py
│   ├── models.py
│   ├── youtube.py
│   ├── ai.py
│   ├── style.py
│   ├── mailer.py
│   ├── tokens.py
│   ├── pipeline.py
│   ├── scheduler.py
│   ├── cli.py
│   ├── routes/
│   │   ├── auth.py
│   │   ├── review.py
│   │   └── panel.py
│   ├── templates/
│   └── static/
├── scripts/
├── tests/
├── docs/aprendizaje.md      # registro de aprendizaje (concepto, descripción, estado)
├── data/dev.db              # entorno dev (APP_ENV=dev)
├── data/app.db              # entorno prod (APP_ENV=prod)
├── .env.example             # plantilla documentada
├── .env.dev                 # valores reales de desarrollo (600, sin commitear)
├── .env.prod                # valores de producción, solo al final (§11.4)
├── pyproject.toml
└── README.md
```

Las skills se crean al inicio de cada fase en `.opencode/skills/<id>/SKILL.md`.

---

## 5. Comandos

Todo comando que toca configuración, DB, OAuth o YouTube necesita `APP_ENV`
(`dev` | `prod` | `test`), exportado **en el shell**: sin él la app no arranca
(`app.config.ConfigError`) y el entorno equivocado podría apuntar al canal
equivocado. `test` no lee ningún `.env` (lo fija `tests/conftest.py`).

```bash
# Instalación
uv sync                      # o: pip install -e .

# Desarrollo (canal secundario, data/dev.db)
APP_ENV=dev uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

# OAuth inicial (canal dev; requiere el puerto del callback libre)
APP_ENV=dev python -m app.cli authorize

# Ejecución manual
APP_ENV=dev python -m app.cli check
APP_ENV=dev python -m app.cli backfill --days 7

# Bootstrap de estilo (extrae historial y genera el perfil v1)
APP_ENV=dev python -m app.cli style-bootstrap

# Generación de borradores y feedback loop de estilo (fases 2.3 y 2.4)
APP_ENV=dev python -m app.cli draft --limit 10
APP_ENV=dev python -m app.cli style-refresh
APP_ENV=dev python -m app.cli style-revert

# Envío de emails de borradores — 1 por comentario, cola por drafts.emailed_at
APP_ENV=dev python -m app.cli mail --limit 10

# Verificación de credenciales (1 lectura YouTube + 1 Gemini + login SMTP)
APP_ENV=dev python scripts/check_credentials.py

# Tests y lint (no necesitan APP_ENV: lo fija tests/conftest.py)
pytest -q
ruff check .

# Migraciones (SQLite) — con APP_ENV=dev crea/migra data/dev.db
APP_ENV=dev alembic current              # versión aplicada
APP_ENV=dev alembic upgrade head         # aplica migraciones pendientes
APP_ENV=dev alembic revision --autogenerate -m "descripcion"
```

No agregar comandos a esta lista hasta que existan y funcionen.

---

## 6. Convenciones

- Código e identificadores en inglés; documentación y textos de usuario en español.
- Type hints en todo el código nuevo.
- Funciones pequeñas; lógica de negocio en módulos, no en rutas.
- SQLAlchemy 2.0 (select moderno); no SQL crudo salvo justificación.
- Errores explícitos; no silenciar excepciones.
- Fechas en UTC.
- Configuración por entorno; nada hardcodeado (canal, modelo, topes, remitente).
- Sin dependencias nuevas sin justificar y acordar.

---

## 7. Flujo de trabajo por paso

**0. Preparación de fase (solo al iniciar una fase nueva):** explicar brevemente al usuario:

- qué vamos a construir y qué problema resuelve;
- qué arquitectura, componentes e infraestructura intervienen;
- qué tecnologías, herramientas y conceptos técnicos utilizaremos;
- cómo se relacionan los componentes y cuál será el flujo de funcionamiento;
- qué conocimientos nuevos debería adquirir para entenderlo;
- las decisiones arquitectónicas ya tomadas y las restricciones existentes
  (§2 y `PLAN.md`): **no reabrirlas salvo justificación concreta del usuario**.

  Explicación clara, breve y adaptada a su nivel; sin documentación extensa.
  **La explicación no inicia la implementación: esperar el visto bueno del
  usuario para comenzar.**

Antes de implementar:

1. Releer el paso en `PLAN.md` y los requisitos relacionados.
2. Repetir al usuario: objetivo, entradas, criterio de aceptación, riesgos.
3. Si hay ambigüedad, preguntar antes de escribir código.
4. Decisiones técnicas importantes (arquitectura, alcance, seguridad o
   comportamiento del sistema): clasificarlas como **ya documentadas** en
   `PLAN.md`/`AGENTS.md` (solo referenciar; no reabrirlas sin aprobación),
   **pendientes** (registradas como pendientes en el `PLAN.md`) o **nuevas**.
   Pendientes y nuevas: presentar alternativas breves con ventajas/desventajas,
   indicar la recomendación y **esperar la aprobación del usuario antes de
   implementar**. Decisiones menores que no cambien esos cuatro ejes: tomarlas
   sin consultar.

Durante:

5. Implementar el cambio más pequeño que cumpla el criterio.
6. Agregar o actualizar tests.
7. Ejecutar `pytest -q` y `ruff check .`.
8. Probar el flujo real con mocks o sandbox.

Al cerrar:

9. Mostrar demo/resultado.
10. Actualizar el checkbox del paso en `PLAN.md`.
11. Registrar decisiones nuevas.
12. Actualizar `docs/aprendizaje.md` si aparecieron conceptos técnicos nuevos relevantes.
13. **Esperar checkpoint del usuario antes de avanzar.**

---

## 8. Seguridad

- Uvicorn solo en `127.0.0.1`; acceso vía Tailscale Serve.
- Password admin con Argon2; sesión HttpOnly/Secure/SameSite; CSRF; rate limit; lockout.
- Links de acción: HMAC-SHA256, comparación en tiempo constante, un solo uso, expiración, binding a `draft_id` + `action` + `channel_id`.
- Abrir un enlace nunca publica: los links del email abren la página de revisión (`GET` solo muestra) y toda mutación es un `POST` con token de acción (PLAN §11.5).
- `Referrer-Policy: no-referrer` en páginas con token.
- Tokens OAuth cifrados con Fernet; clave en `.env.dev`/`.env.prod` (600).
- Configuración por entorno: `APP_ENV` (shell) elige `.env.dev`/`.env.prod`; sin él la app no arranca. Tests con `APP_ENV=test` (sin archivo).
- Lecturas: API key restringida a YouTube Data API v3 (`YOUTUBE_API_KEY`) vía `app.youtube.build_service`, sin OAuth — no puede escribir. Token OAuth `force-ssl` (leer y responder) autorizado **solo contra el canal de desarrollo** hasta la Fase final; cambiar de cuenta exige checkpoint (§11.4). El consent screen debe listar el scope vigente y tener ambas cuentas en *Test users*.
- Guard de YouTube (`app/youtube_guard.py`): allowlist de recursos/métodos; bloquea `videos`, `channels`, `playlists` y cualquier `comment.*`/`commentThreads.*` distinto de `list` (lanza `YouTubeGuardError`). La Fase 4 solo puede agregar `comments.insert` y `comments.delete` (undo propio, confirmado por el dueño), con checkpoint.
- Input: truncar y sanitizar comentarios; validar salida de IA contra esquema.
- Prompt injection: comentario delimitado como dato no confiable; el modelo sin tools; aprobación humana.
- Salida HTML escapada; ORM para SQL; sin URLs controladas por usuario (evitar SSRF).
- Logs sin tokens ni texto completo de comentarios.
- systemd como usuario no-root; SSH solo con clave; firewall mínimo.
- Backups cifrados; incluir clave Fernet y secreto HMAC o los backups no sirven.
- No commitear `.env.dev`, `.env.prod`, `data/`, backups ni credenciales (`.env.example` sí es commiteable).

---

## 9. Costo cero

- `FREE_TIER_ONLY=true`; la app no arranca si falta o es false.
- Topes: 50 llamadas IA/día, 5 por ciclo, `max_output_tokens` bajo, input ≤ 1500 caracteres.
- Sin fallback a modelos pagos; sin embeddings pagos.
- Backoff ante 429; no reintentos que multipliquen costo.
- `KILL_SWITCH=true` detiene scheduler y envíos.
- Nunca activar billing; nunca upgradear Oracle.
- Si un proveedor empieza a cobrar, detenerse y consultar.

---

## 10. Testing

- **Nunca** llamar APIs reales en tests. Usar fixtures/mocks de YouTube, Gemini y SMTP.
- Cubrir:
  - árbol de threads y paginación de replies,
  - detección de ya respondidos (YouTube y servicio),
  - dedup, watermark y `resolved`,
  - firma/expiración/un solo uso de tokens,
  - topes de IA y backoff,
  - publicación idempotente y undo,
  - inyección de prompts (best effort),
  - restauración de backups (prueba manual documentada).
- Tests determinísticos; sin sleep innecesario.

---

## 11. Documentación

- `PLAN.md` es la fuente de verdad del alcance y las fases.
- `README.md` (cuando exista): instalación, configuración, operación.
- Runbook en `docs/runbook.md` (Fase 5).
- Registro de aprendizaje en `docs/aprendizaje.md`: solo concepto, descripción breve y estado; actualizarlo al cerrar pasos (§7.12). El estado es propuesta del agente, corregible por el usuario.
- Mantener el registro de decisiones de `PLAN.md` actualizado.
- Comentarios de código solo cuando expliquen el "por qué", no el "qué".

---

## 12. Definición de terminado

Un paso está terminado cuando:

- Cumple el criterio de aceptación del `PLAN.md`.
- Tiene tests que pasan.
- Pasa `ruff`.
- Fue probado con un caso real o fixture representativo.
- No rompe invariantes de seguridad ni de costo.
- Está documentado (si aplica).
- El checkbox del plan está actualizado.
- El usuario dio el checkpoint.

---

## 13. Skills previstas

Crear al inicio de la fase correspondiente, no antes:

| Skill | Cuándo | Contenido |
|---|---|---|
| `.opencode/skills/tdd-fastapi/SKILL.md` | Transversal (creada) | TDD estricto, pytest, mocks, quality gates y reporte de aprendizaje |
| `.opencode/skills/gemini-style/SKILL.md` | Fase 2 (creada) | Perfil de estilo, prompt, few-shot, feedback loop, topes |
| `.opencode/skills/youtube-api/SKILL.md` | Fase 1 | Paginación, cuota, árbol de replies, detección de respondidos |
| `.opencode/skills/oracle-deploy/SKILL.md` | Fase 5 | VM, systemd, Tailscale, backups, runbook |
| `.opencode/skills/security-review/SKILL.md` | Fase 4–5 | Checklist de auth, tokens, prompt injection, abuso |

---

## 14. Registro de decisiones

| Fecha | Decisión |
|---|---|
| 2026-12-10 | Python + FastAPI + SQLite |
| 2026-12-10 | Gemini free tier; sin billing |
| 2026-12-10 | Gmail SMTP + App Password |
| 2026-12-10 | Oracle Always Free (2 OCPU/12 GB) |
| 2026-12-10 | Tailscale Serve privado |
| 2026-12-10 | Admin único; sin registro de usuarios |
| 2026-12-10 | Estilo desde historial + auto-versionado |
| 2026-12-21 | Publicar en 2 clics + deshacer 5 min: el link del email abre la página de revisión y solo un `POST` confirmado publica (PLAN §11.5) |
| 2026-12-10 | Top-level + respuestas dirigidas al youtuber |
| 2026-12-10 | Spam con IA corta; emoji-only local |
| 2026-12-10 | Sin sugerencia de no responder |
| 2026-12-10 | Reclaim aceptado + backups 2 destinos + runbook |
| 2026-12-17 | Scope `youtube.readonly` hasta Fase 4 + guard de allowlist `app/youtube_guard.py`; único borrado posible = undo 5 min de comentario propio con confirmación del dueño |
| 2026-12-18 | Lecturas por API key (no puede escribir) hasta Fase 4; `youtube.readonly` no sirve para leer comentarios (403), `force-ssl` recién en Fase 4 |
| 2026-12-20 | Desarrollo contra un canal de descarte con token `force-ssl` (leer y responder); el canal real se conecta recién al final (`YOUTUBE_CHANNEL_ID` + re-auth + checkpoint) |
| 2026-12-21 | Config por entorno (paso 0.4): `APP_ENV` (`dev`/`prod`/`test`) **desde el shell** elige `.env.dev`/`.env.prod` (en `test`, ningún archivo); ausente/desconocido = no arranca; DB separada (`data/dev.db` / `data/app.db`); `.env` eliminado |
| 2026-12-22 | Metodología de aprendizaje: explicación de preparación por fase (con decisiones ya tomadas y restricciones, sin reabrirlas), decisiones técnicas clasificadas (ya documentadas / pendientes / nuevas) con aprobación del usuario, y registro de conceptos en `docs/aprendizaje.md` (§7) |
| 2026-12-23 | Cadena de modelos free-tier (aprobada por el usuario): `GEMINI_MODELS` ordenada (Flash primero, Lite de respaldo) reemplaza a `GEMINI_MODEL`; `AIClient` pasa al siguiente modelo ante cualquier fallo (429 reintenta una vez en el mismo antes), cada intento cuenta contra los topes antes de llamarse, `Draft.model` registra quién respondió; demo 2.3 = 10/10 categorías |
| 2026-12-23 | Email y links (3.1): cola por `drafts.emailed_at` con desencolado atómico (envío + tokens + auditoría en la misma transacción); `app/tokens.py` (HMAC-SHA256, solo hash en BD) construido en 3.1 porque los botones del email exigen links firmados — 3.2 solo agrega las rutas; SMTP con factory inyectable y topes `TOKEN_TTL_HOURS=72` / `EMAIL_MAX_PER_RUN=20` |
| 2026-12-23 | Rutas de acción (3.2): `GET /p/{token}` solo muestra (página de revisión/resultado) y nunca escribe; `POST` es la única vía que muta, con re-verificación total (firma → hash → binding → un solo uso → estado) antes de consumir; `sign_action` con `ttl: timedelta` (undo = `UNDO_WINDOW_MINUTES`); undo emitido en el `Location` del 303 con solo-hash en BD; body parseado a mano (sin `python-multipart`); en Fase 3 `publish` solo registra la `Decision` (opción A); `rate limit`/CSRF quedan para 3.3 |
| 2026-12-24 | Panel + auth (3.3; scope y decisiones (a)/(a)/(a) aprobados): `app/auth.py` con Argon2id (`argon2-cffi`, ya en el stack §3) para `ADMIN_PASSWORD_HASH`, sesión **stateless** HMAC en cookie `panel_session` (HttpOnly, SameSite=lax, Secure solo si `BASE_URL` es https, `SESSION_TTL_HOURS=12`) y rate limit **en memoria** por IP (`LOGIN_MAX_ATTEMPTS=5`/`LOGIN_LOCKOUT_MINUTES=15` → 429 incluso con la contraseña correcta); CSRF = `HMAC(session_secret, "csrf"|sesión)` en todo `POST` del panel; la máquina de estados se extrajo a `app/actions.py` (compartida por links y panel, actor `link`/`panel`); URLs de acción por `GET` → 405; `LoginRequired` → GET redirige a login y POST responde 403; editor de estilo diferido a 3.3b |

---

## 15. Advertencias

- No crear archivos fuera de la fase actual sin acordarlo.
- No ejecutar comandos destructivos (`rm -rf`, borrar DB, revocar tokens) sin confirmación.
- No modificar `PLAN.md` en su alcance sin aprobación; sí actualizar checkboxes y registro.
- No inventar IDs, credenciales, cuotas ni endpoints de API.
- Nunca escribir ni ejecutar scripts o comandos que muten el canal de YouTube (subir/borrar/modificar videos, moderar u ocultar comentarios, borrar comentarios ajenos). En desarrollo, toda prueba contra la API real es de solo lectura salvo las acciones aprobadas de la Fase 4; el código de la app debe pasar siempre por `app/youtube_guard.py` (PLAN §11.4).
- Todo desarrollo y testing se hace contra el **canal de desarrollo**; nunca cambiar `YOUTUBE_CHANNEL_ID` al canal real ni probar acciones contra él sin checkpoint (PLAN §11.4).
- Si una API cambia o un requisito es ambiguo, detenerse y preguntar.
- Ante duda de costo o seguridad, la respuesta por defecto es **no** y consultar.
