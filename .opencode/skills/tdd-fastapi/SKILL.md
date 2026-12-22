---
name: TDD FastAPI
description: >-
  Use when implementing features, fixing bugs, or refactoring in this FastAPI
  project. Enforces strict RED → GREEN → REFACTOR with pytest, fast SQLite test
  databases, mocks for YouTube/Gemini/SMTP, security and free-tier checks, and a
  mandatory learning report.
---

# TDD — FastAPI / SQLAlchemy / pytest

## Propósito

Aplicar **Test-Driven Development estricto** en cada feature, bugfix o refactor de este proyecto.

Ciclo obligatorio: **RED → GREEN → REFACTOR → REGRESIÓN**.

El objetivo es código confiable, mantenible y bien testeado, y que el desarrollador pueda
explicar cada decisión técnica.

> Contexto del proyecto: leer siempre `PLAN.md` y `AGENTS.md` antes de empezar.
> Invariantes que los tests deben proteger: aprobación humana, costo cero (free tier),
> un solo canal, IA no pública, secretos, retención 30 días y fidelidad de estilo.

---

## 1. Entender el requisito

Antes de escribir código:

- Identificar comportamiento esperado y criterio de aceptación (está en `PLAN.md`).
- Inspeccionar el código de producción y los tests existentes.
- Respetar la arquitectura y convenciones del proyecto (ver `AGENTS.md`).
- Identificar escenarios positivos, negativos, de borde y de seguridad.
- Identificar dependencias externas y efectos secundarios:
  YouTube Data API, Gemini, Gmail SMTP, Tailscale, scheduler, SQLite.
- Revisar fixtures, factories y fakes existentes antes de crear nuevos.
- Verificar que el cambio no rompa los invariantes del proyecto.

No inventar requisitos ni decisiones de arquitectura. Si hay ambigüedad, preguntar.

Los tests verifican **comportamiento observable**, no detalles internos de implementación.

---

## 2. Escribir los tests primero (RED)

Antes de tocar código de producción:

- Escribir tests que describan el comportamiento esperado.
- Usar `pytest` y las convenciones del proyecto.
- Reutilizar fixtures/factories cuando existan.
- Cubrir permisos, validación, manejo de errores, estados y aislamiento por `channel_id`.
- Preferir comportamiento observable (respuesta HTTP, estado en DB, email enviado, llamada externa).

### Independencia de tests

Cada test debe poder ejecutarse solo:

- Nunca depender de que otro test corra primero.
- Nunca depender de datos creados o modificados por otro test.
- Preparar datos con factories, fixtures o setup local.
- Evitar estado mutable compartido.
- Cuidar el scope de los fixtures para evitar filtraciones.
- Los tests deben pasar individualmente y en la suite completa.

### Verificar RED

Ejecutar los tests nuevos **antes** de implementar:

```bash
pytest tests/<archivo>::<test> -q
```

Verificar que fallan **por la razón esperada**.
Un error de import, sintaxis, dependencia faltante o configuración de DB **no** es un RED válido.

No avanzar hasta verificar RED.

---

## 3. Patrones de test para este stack

### 3.1 FastAPI

- Usar `TestClient` de `fastapi.testclient`.
- Sobrescribir dependencias con `app.dependency_overrides` (`get_db`, auth, clock, clientes).
- Testear status code, body, headers, cookies, redirects y efectos en DB.
- Limpiar `dependency_overrides` al finalizar cada test.
- Para auth: fixture de sesión/CSRF; testear acceso sin sesión, con sesión y con token inválido.
- Preferir endpoints síncronos salvo necesidad real de `async`; si es async, usar
  `pytest-asyncio` y `httpx.AsyncClient`.

### 3.2 SQLAlchemy + SQLite

- Usar una DB SQLite temporal por test (`tmp_path`) o en memoria con `StaticPool`.
- Crear el esquema con `Base.metadata.create_all` en el fixture de test.
- Inyectar una sesión nueva por test; no compartir sesiones entre tests.
- Probar constraints e índices relevantes (`comment_id` único, `drafts.comment_id` único).
- Testear transiciones de estado (`new → drafted → published/rejected/resolved/failed`).
- Para migraciones futuras: testear que el esquema esperado existe.

### 3.3 Clientes externos (nunca llamar APIs reales)

Envolver las APIs detrás de interfaces inyectables:

- `YouTubeClient` (list threads, list replies, insert, delete)
- `GeminiClient` (generate reply)
- `Mailer` (send email)
- `Clock` (UTC ahora)

En tests, usar **fakes** o `monkeypatch`/`unittest.mock`. Nunca hacer red real.

Casos a cubrir:

- YouTube: paginación, replies anidadas, comentarios deshabilitados, 403 quota, 404 borrado.
- Gemini: JSON válido, JSON inválido, `429`, timeout, tope diario alcanzado.
- Gmail: envío exitoso, error SMTP, mensaje HTML + texto plano.
- Tailscale/red: simular acceso permitido/denegado si aplica.

### 3.4 Tiempo y scheduler

- Inyectar un `Clock` o congelar el tiempo; no usar `sleep`.
- Testear expiración de tokens, ventana de undo (5 min) y watermark de forma determinística.
- Ejecutar funciones de job directamente, no esperar al scheduler.
- Testear que el lock evita ciclos solapados.
- **Test clave:** ningún job/scheduler llama a `comments.insert`.

### 3.5 Seguridad

Cubrir como mínimo:

- Token HMAC: firma válida, manipulada, expirada, reutilizada.
- Acceso al panel sin sesión → rechazado.
- CSRF faltante/inválido → rechazado.
- Rate limit y lockout.
- Prompt injection: un comentario con instrucciones no altera el esquema ni el flujo.
- No existe endpoint que acepte prompts arbitrarios.
- Secretos no aparecen en logs/respuestas.

### 3.6 Costo cero / free tier

- La app no arranca si `FREE_TIER_ONLY` no es `true`.
- Tope diario y por ciclo detienen las llamadas.
- No hay fallback a modelos pagos.
- Emoji-only no llama a Gemini.
- `KILL_SWITCH` detiene scheduler y envíos.

### 3.7 Dominio del producto

- Se excluyen comentarios propios, ya respondidos y `resolved`.
- Se detectan replies dirigidas al youtuber.
- Dedup por `comment_id` y watermark inicial.
- Un email por comentario nuevo.
- Publicación idempotente y undo dentro de 5 min.
- Perfil de estilo versionado y reversible.
- Spam → respuesta corta; emoji-only → emoji local.

### 3.8 Estructura sugerida

```
tests/
├── conftest.py          # app, client, db, auth, fakes
├── unit/                # lógica pura (tokens, estilo, filtros)
├── integration/         # rutas + DB + fakes
└── fixtures/            # JSON de YouTube, respuestas Gemini
```

Nombrar tests como `test_<comportamiento>_<condición>_<resultado>`.
Usar Arrange–Act–Assert y `pytest.mark.parametrize` para bordes.

---

## 4. Implementar (GREEN)

Solo después de un RED válido:

- Implementar el **mínimo** código de producción que satisface los tests.
- Preservar límites arquitectónicos y convenciones.
- Evitar cambios no relacionados y abstracciones prematuras.
- No agregar dependencias innecesarias.
- **No debilitar, borrar ni modificar tests válidos** para que pasen.

Ejecutar los tests objetivo:

```bash
pytest tests/<archivo> -q
```

Verificar GREEN. Si fallan, investigar y corregir la implementación.

---

## 5. Refactor

Solo después de GREEN:

- Mejorar legibilidad y mantenibilidad.
- Eliminar duplicación innecesaria.
- Mantener responsabilidades en los módulos correctos.
- Preservar comportamiento.
- Evitar cambios arquitectónicos innecesarios.

Volver a correr los tests relevantes. Todo debe seguir en verde.

---

## 6. Regresión completa

Antes de declarar terminado:

```bash
pytest -q
ruff check .
```

- Investigar **todos** los fallos inesperados.
- Distinguir regresiones introducidas de fallos preexistentes o de infraestructura.
- Reportar tests que no pudieron ejecutarse.
- **Nunca afirmar verificación exitosa sin haber ejecutado los comandos.**

La suite completa es un quality gate obligatorio.

---

## 7. Excepciones

No saltear el flujo TDD en silencio. Excepciones posibles:

- Cambios solo de documentación.
- Formato o comentarios sin impacto en comportamiento.
- Spikes/investigación exploratoria.
- Casos donde escribir el test primero es técnicamente imposible.

Para cualquier excepción:

1. Explicar por qué TDD no aplica.
2. Describir riesgos.
3. Proponer estrategia alternativa de verificación.
4. **Esperar aprobación explícita** antes de continuar sin TDD.

Para refactors sin cobertura: primero escribir **tests de caracterización** del comportamiento actual.

---

## 8. Quality gates

No saltear ningún gate:

- **RED:** tests escritos y fallo esperado verificado.
- **GREEN:** implementación mínima y tests objetivo pasando.
- **REFACTOR:** código revisado y tests relevantes pasando.
- **FINAL:** suite completa ejecutada y resultados reportados.

No avanzar si el gate actual no está verificado.

---

## 9. Git y despliegue

El desarrollador mantiene el control de Git y del despliegue. Sin aprobación explícita:

- No crear commits.
- No hacer push.
- No crear ni mergear PRs.
- No desplegar a ningún entorno.
- No ejecutar operaciones destructivas de Git.
- No descartar, sobrescribir ni resetear cambios preexistentes.

Inspeccionar el estado de Git y los cambios existentes antes de modificar archivos.
La implementación local y la ejecución de tests sí están permitidas dentro del alcance pedido.

---

## 10. Reporte de aprendizaje obligatorio

Después de cada implementación, entregar un informe educativo:

1. **Comportamiento:** ¿qué funcionalidad o bug se abordó?
2. **Estrategia de testing:** ¿por qué se eligieron esos tests?
3. **Cobertura:** ¿qué escenarios verifica cada test?
4. **RED:** ¿qué falló y por qué?
5. **GREEN:** ¿qué implementación hizo pasar los tests?
6. **REFACTOR:** ¿qué mejoras se hicieron?
7. **Arquitectura:** ¿qué módulos y responsabilidades intervinieron?
8. **Trade-offs:** ¿qué decisiones se tomaron y qué alternativas había?
9. **Aprendizaje:** conceptos de FastAPI, SQLAlchemy, pytest, DI, mocking, seguridad o TDD
   que el desarrollador debería poder explicar.
10. **Limitaciones:** ¿qué queda sin verificar o se podría mejorar?

Usar ejemplos concretos de la implementación real. No limitarse a listar archivos.
Si el reporte introduce conceptos nuevos relevantes, agregarlos al registro
`docs/aprendizaje.md` (nombre, descripción breve, estado; el usuario puede
corregir el estado).

---

## 11. Entrega final

Resumir:

- Comportamiento esperado implementado.
- Archivos de producción modificados.
- Tests creados o modificados.
- Resultados de RED, GREEN y REFACTOR.
- Resultado de la suite completa.
- Decisiones arquitectónicas y trade-offs.
- Limitaciones pendientes.
- Confirmación de que no se hizo commit, push, PR, merge ni deploy sin aprobación.

Nunca declarar el trabajo terminado si algún quality gate obligatorio quedó sin verificar.
