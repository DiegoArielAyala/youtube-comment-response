# Registro de aprendizaje

Conceptos técnicos del proyecto, en tres columnas: nombre, qué significa o para
qué sirve, y estado (`Pendiente` / `Aprendido`). Se actualiza al cerrar pasos
(`AGENTS.md` §7.12). Los estados son una propuesta del agente según lo
trabajado; el usuario puede corregirlos. Evitar conceptos triviales, demasiado
específicos o descripciones extensas.

| Concepto | Descripción | Estado |
|---|---|---|
| OAuth 2.0 y refresh tokens | Autorización delegada a Google para actuar en nombre del dueño; el refresh token renueva el acceso sin repetir el consent flow (el nuestro dura 7 días por estar en modo Testing) | Aprendido |
| API key vs. OAuth | La API key solo lee: por diseño de Google no puede escribir; OAuth acredita al dueño del canal para responder | Aprendido |
| Fernet (cifrado simétrico) | Cifra los tokens OAuth guardados en la BD; sin la clave del `.env` no se pueden descifrar | Aprendido |
| SQLAlchemy y ORM | Mapeo de tablas Python ↔ SQL: el esquema vive en `app/models.py` y se evita SQL crudo | Aprendido |
| Alembic (migraciones) | Versiona los cambios del esquema de SQLite; un test impide que el modelo y las migraciones diverjan | Aprendido |
| Concurrencia en SQLite | Transacciones y bloqueos (`SQLITE_BUSY`): con replay acotado, escrituras simultáneas no pierden dedup ni watermark | Aprendido |
| TDD (RED → GREEN → REFACTOR) | El test se escribe primero y debe fallar por la razón esperada; solo entonces se implementa | Aprendido |
| Inyección de dependencias y mocks | Inyectar los clientes externos (YouTube, Gemini) para poder testear sin llamadas reales a la red | Aprendido |
| Límites de cuota y backoff (429) | Los proveedores limitan llamadas por período; el backoff espera y reintenta sin multiplicar costo (Fase 2.1) | Aprendido |
| Lifespan de FastAPI | Hook de arranque/apagado de la app; ahí vive el guard que impide arrancar con `FREE_TIER_ONLY=false` (Fase 2.1) | Aprendido |
| Protocol de typing | Contrato estructural sin herencia: el wrapper acepta cualquier objeto con `generate(...)`, típico del inyección de dependencias (Fase 2.1) | Aprendido |
| Bootstrap / cold start | De dónde sale el conocimiento del estilo antes de tener feedback de ediciones: respuestas históricas + un primer perfil (Fase 2.2) | Aprendido |
| Few-shot (ejemplos en el prompt) | Instrucciones fijas + ejemplos reales delimitados como datos para que el modelo imite un estilo concreto (Fases 2.2–2.3) | Aprendido |
| Esquema de salida validado | La respuesta del modelo es JSON que se valida contra un esquema (Pydantic) antes de confiar en ella (Fase 2.2) | Aprendido |
| Versionado de artefactos de IA | El perfil es inmutable por versión: regenerar crea v2, desactiva v1 y permite revertir (Fases 2.2–2.4) | Aprendido |
| Feedback loop (aprendizaje por correcciones) | Las ediciones humanas se guardan como ejemplos de mayor peso; cada 10 ediciones o 7 días se recalcula el perfil con 1 llamada, y el revert es un cambio de flag sin costo (Fase 2.4) | Aprendido |
| Cadena de modelos con fallback | Lista ordenada de modelos: si el principal falla (503/429/500) se prueba el siguiente, contando cada intento contra los topes antes de hacerlo, para degradar sin perder el control de costo (Fase 2.3) | Aprendido |
| Truncamiento por MAX_TOKENS | El tope de tokens de salida corta la respuesta a la mitad (JSON roto) si el modelo necesita más; se mide el consumo real y se ajusta el tope (perfil ~373 tokens, tope 500; Fase 2.3) | Aprendido |
| Coerción de tipos en esquemas Pydantic | Un validador acepta la forma que el modelo realmente devuelve (dict) y la convierte al contrato del esquema (string) en vez de fallar el pipeline entero (Fase 2.3) | Aprendido |
| Settings complejos desde variables de entorno | pydantic-settings decodifica listas como JSON; `NoDecode` + validador permite el formato `a,b` legible en los `.env` (Fase 2.3) | Aprendido |
| Prompt injection | Un comentario con instrucciones engañosas intenta manipular al modelo; se defiende delimitándolo como dato no confiable, escapando sus etiquetas y saneando caracteres de control, más la validación del esquema de salida (Fase 2.5) | Aprendido |
| Tokens firmados HMAC | Links de acción firmados con HMAC-SHA256 (payload + firma) y expiración; solo se guarda el hash en la BD, nunca el link usable (Fase 3.1; el un solo uso y las rutas llegan en 3.2) | Aprendido |
| SMTP con STARTTLS | Protocolo de envío de correo: conexión al puerto 587, cifrado con STARTTLS y login con la App Password de Gmail (Fase 3.1) | Aprendido |
| Email multipart (HTML + texto) | Un email lleva dos versiones del mismo contenido (`multipart/alternative`): HTML con botones y texto plano de respaldo para cualquier cliente (Fase 3.1) | Aprendido |
| Autoescape en plantillas | Jinja2 escapa por defecto `<`, `>` y `&` en HTML: el texto del comentario no puede inyectar marcado en el email (Fase 3.1) | Aprendido |
| Dependencias de FastAPI (`Depends` / `Annotated`) | Inyección de dependencias: la ruta pide `Session`/`Settings` y FastAPI los entrega; con `Annotated[X, Depends(f)]` se evita el flag B008 de ruff y los tests siguen pudiendo sobreescribirlos con `dependency_overrides` (Fase 3.2) | Aprendido |
| Middleware HTTP | Capa intermedia que envuelve cada petición/response de la app: la usamos para poner `Referrer-Policy: no-referrer` en todas las respuestas, sin repetirlo en cada ruta (§11.5, Fase 3.2) | Aprendido |
| Redirect 303 (See Other) | Tras un `POST` exitoso el servidor responde 303 y el navegador hace un `GET` a la página de resultado: evita re-enviar el formulario al recargar (Fase 3.2) | Aprendido |
| Argon2id | Hash de contraseñas lento por diseño (memoria + tiempo): la BD solo guarda el hash y verificar una contraseña cuesta lo mismo que generarla, lo que frena la fuerza bruta (Fase 3.3) | Aprendido |
| Cookie de sesión firmada (HMAC stateless) | La cookie lleva un token firmado con `SESSION_SECRET` y expiración; el servidor no guarda sesiones en la BD y sin la firma no se puede falsificar; `HttpOnly` impide que el JavaScript la lea (Fase 3.3) | Aprendido |
| CSRF y token por formulario | Cross-Site Request Forgery: un sitio ajeno hace que tu navegador envíe un `POST` con tu cookie; se evita exigiendo un token secreto embebido en cada formulario y validado en el servidor (Fase 3.3) | Aprendido |
| SameSite y rate limit/lockout | `SameSite=lax` restringe que las cookies viajen en peticiones cross-site; el rate limit cuenta intentos fallidos por IP y bloquea (429) durante una ventana, en memoria (Fase 3.3) | Aprendido |
| Thinking tokens (Gemini) | Antes de responder, los modelos `gemini-3.5-flash` "piensan" y esos tokens de razonamiento salen del mismo tope que la respuesta: podía consumir 478–1900 de 2048 y dejar el JSON truncado; se desactiva con `thinking_budget=0` (los `*-lite` no piensan y rechazan la opción) (3.3b) | Aprendido |
| Whitelist de mensajes flash | Tras un `POST`, el resultado se muestra con `?notice=…` mapeado en el servidor contra una lista fija: el query nunca se refleja en la página, así que no hay superficie de XSS (3.3b) | Aprendido |
| Hashing de contraseñas (Argon2) | Guarda la contraseña admin solo como hash irreversible; verificarla compara en vez de recuperarla (Fase 3.3) | Pendiente |
| Scheduler (APScheduler) | Ejecuta el ciclo de revisión cada 30–60 min dentro del proceso, con lock para evitar ciclos solapados (Fase 5.1) | Pendiente |
