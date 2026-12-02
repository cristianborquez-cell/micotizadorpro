# Cotizador Pro - Estado y memoria permanente

_Última actualización: 2026-12-02_

## Resumen
Cotizador Pro es una aplicación web (Render + Postgres) con APK Android (WebView remoto). Incluye cotización, historial, PDF, envío por correo/WhatsApp, licencias, perfiles de emisor y búsqueda de precios.

## URLs y despliegue
- **App web:** https://micotizadorpro.onrender.com
- **APK:** https://micotizadorpro.onrender.com/download/apk
- **Health:** https://micotizadorpro.onrender.com/health
- **Deploy:** push a `main` en GitHub (`cristianborquez-cell/micotizadorpro`) -> Render auto-deploy.
- **APK:** carga la web remota; no requiere recompilar para cambios web. Recompilar solo si hay cambios nativos.

## Stack / archivos clave
- `local_server.py`: backend Python stdlib, API, auth, sesiones, licencias, perfiles, envío email, scraper/agente.
- `frontend/cotizador.html`: UI principal, cotización, PDF, búsqueda de precios, render min/med/max.
- `frontend/server_bridge.js`: barra superior, sesión, keepalive, bridge APK.
- `frontend/login.html`, `frontend/android_login.html`: login web/APK.
- `frontend/admin.html`: panel admin.
- `frontend/sw.js`: service worker `cotizador-v6` (network-first).
- `tools/local_price_agent.py`: agente local híbrido (IP residencial del usuario) para procesar jobs de scraping.
- `.github/workflows/keepalive.yml`: workflow keepalive (requiere token GitHub con scope `workflow` para subirlo por API; se puede agregar manualmente).

## Funcionalidades implementadas

### Auth / Licencias / Perfil
- Login con mensajes claros; sesiones persistentes en DB (tabla `sessions`).
- Licencia activada al crear cuenta con PIN; en Render/Postgres ignora device de contenedor.
- Perfil de emisor por usuario (`/api/profile`), mostrado en encabezado PDF; validación RUN/RUT módulo 11.
- Admin: recuperación/reset con código temporal (30 min, un solo uso), botón “Salir”.

### Cotización / Envío
- Email por Brevo HTTP API (`BREVO_API_KEY`) con remitente verificado (`SMTP_FROM`/`BREVO_SENDER`), fallback SMTP IPv4. Reply-To/CC al emisor.
- WhatsApp: comparte PDF vía puente nativo Android; en web flujo normal.
- PDF incluye datos de emisor.

### UI Web/APK
- Web: acciones en sidebar izquierdo; badge `🌐 v4.0 Web`.
- APK (UA `CotizadorProApp/1.1`): barra superior compacta, botón `☰ Acciones`, modo compacto, safe-area, ajustes de tamaño/márgenes. Cambios UI por detección UA en web.
- Keepalive cliente: `server_bridge.js` hace ping a `/health` cada 30s mientras la app está abierta.

### Búsqueda de precios (estado actual)
- **Sin ScraperAPI/proxies externos configurables**. Scraper propio embebido en backend.
- Endpoint interno: `POST /api/scraper/fetch` (fetch directo con headers UA, gzip/deflate, detección básica bloqueo/captcha).
- Endpoint agente: `POST /api/agent/scrape` (extrae precios, retorna `min/med/max/valor`, mensajes humanizados, fallback Jina Reader y DDG).
- Frontend usa agente interno primero; luego worker/fallbacks. Limpia estado antes de cada búsqueda e invalida caché de consulta.
- **Resultados con selección:** por tienda muestra botones **Menor / Medio / Mayor**; global muestra **Usar menor/medio/mayor global**.
- **Estimación interna:** devuelve rango min/med/max (±15%) con botones seleccionables.
- **Fallback seguro:** si no hay precio automático o hay bloqueo/captcha, muestra mensaje humanizado del agente y enlaces **“Abrir sitio”** (homepage segura, sin adivinar rutas que den 404).
- **Tolerancia ortográfica:** normalización/corrección básica en búsqueda.
- **Watchdog adaptativo:** extiende tiempo si hay progreso; topes duros para evitar cuelgues.

### Agente híbrido local (Punto 3)
- Jobs en memoria con TTL:
  - `POST /api/agent/jobs` (auth usuario) crea job.
  - `GET /api/agent/jobs/pending?token=...` (LOCAL_AGENT_TOKEN) lista pendientes.
  - `POST /api/agent/jobs/:id/result` (LOCAL_AGENT_TOKEN) entrega resultado.
  - `GET /api/agent/jobs/:id` consulta estado/resultado.
- `tools/local_price_agent.py`: corre en PC del usuario (IP residencial), hace polling, scrapea y devuelve resultados.
- Frontend puede crear/poll job como fallback cuando no obtiene precio.
- **Requiere env var en Render:** `LOCAL_AGENT_TOKEN`.

## Problemas conocidos / limitaciones
- **Scraping desde datacenter (Render) bloqueado** por muchos sitios (403/captcha/JS). Jina Reader ayuda en algunos casos, pero no garantiza 100%.
- **ML API** puede devolver 403 desde Render/browser en algunos contextos.
- **Extracción automática** puede mezclar ruido (filtros/rangos) con precios reales; se agregaron heurísticas, pero requiere ajuste por sitio.
- **GitHub Actions keepalive** no se pudo subir por API (404, probable falta scope `workflow` en token). El keepalive real implementado es client-side cada 30s mientras la app está abierta.
- **Render Postgres free**: vence/suspende **2026-12-22** si no se actualiza; requiere acción de usuario (upgrade/export `pg_dump`).

## Seguridad / operaciones
- **Rotar credenciales/tokens** expuestos en chats/logs anteriores (GitHub token, etc.). No guardar secretos en repo.
- Definir `LOCAL_AGENT_TOKEN` en Render para el agente híbrido.
- Mantener `BREVO_API_KEY`, `SMTP_FROM`/`BREVO_SENDER` configurados en Render.

## Commits relevantes (recientes)
- `c99c09c` - Scraper custom embebido backend.
- `65c604a` - Min/med/max por sitio y selección global.
- `490bc20`, `60e1efe`, `00f1857`, `33f2e73` - Agente humanizado + enlace “Abrir sitio”.
- `73e00e9` - Top resultados web globales.
- `303c80f`, `00df230` - Agente interno `/api/agent/scrape` conectado al flujo.
- `6e9bc88` - Mensajes agente siempre + múltiples patrones URL.
- `bde3af1`..`71c20b3` - Mejoras extracción, timeouts, paralelismo, manejo watchdog/mensajes.
- `0345b56`, `83a0cf0`, `5448dda` - Fallback “Abrir sitio”, fix sintaxis backend.
- `3cdec2e`, `20bc02c`, `f1d69d4` - Jobs híbridos, watchdog adaptativo, agente local.
- `476d631` - Keepalive 30s en `server_bridge.js`.
- `c633172`, `1001336`, `c907a36` - Fix TDZ en búsqueda.
- `42c94f7`, `79321ca`, `3d2e433` - Fix enlaces (sin www.www, sin rutas adivinadas 404).
- `5281c5a` - Jina Reader fallback + filtro ruido precios.
- `2f4354b` - Estimación con min/med/max seleccionable.

## Próximos pasos sugeridos
1. Probar con `LOCAL_AGENT_TOKEN` + `tools/local_price_agent.py` para validar extracción automática con IP residencial.
2. Afinar extracción por sitio (selectores/reglas por dominio) para Sodimac/Easy/Falabella/Paris/chocalan/todomelipilla.
3. Mostrar min/med/max también cuando precio viene de agente local híbrido con varios candidatos.
4. Agregar monitor externo (UptimeRobot/cron-job.org) para keepalive 24/7.
5. Gestionar vencimiento de Render Postgres antes de 2026-12-22.