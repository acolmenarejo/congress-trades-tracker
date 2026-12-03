# Congress Trades Tracker — contexto para Claude

Sigue transacciones bursátiles de miembros del Congreso de EEUU (STOCK Act).
Monorepo: `backend/` (FastAPI + SQLite), `frontend/` (React/Vite), `bot/`
(Telegram, wrappers finos sobre `backend/app/bot_*.py`).

## En vivo

- Frontend: https://congress-trades-tracker.netlify.app (Netlify)
- Backend: https://congress-trades-tracker-api.vercel.app (Vercel, Python nativo)
- Repo: https://github.com/acolmenarejo/congress-trades-tracker (público — necesario
  para minutos de GitHub Actions ilimitados gratis)
- Bot Telegram: @CongressCalls_bot

Todo gratis, sin tarjeta en ningún proveedor. Netlify y Vercel se desplegaron
vía sus CLIs (`netlify`, `vercel`), **no** están conectados al repo de GitHub
para auto-deploy — cada cambio requiere redeploy manual (ver más abajo).

## Arquitectura y por qué es así

**La base de datos es un fichero SQLite commiteado al repo**
(`backend/data/congress_trades.db`). GitHub Actions la actualiza y hace push
de vuelta. Esto es deliberado (capa gratuita sin volumen persistente de pago),
pero tiene una consecuencia importante: **Vercel sirve esa DB en modo
solo-lectura en producción**. Cualquier código que corra en el backend de
Vercel y necesite escribir (cache de precios, estado del bot) debe degradar
con gracia (try/except) o directamente no ejecutarse ahí — ver `app/prices.py`
y el diseño del bot más abajo.

**El bot de Telegram NO corre en Vercel.** Su lógica real vive en
`backend/app/bot_commands.py` y `backend/app/bot_notify.py` (import desde
`app/` a propósito — ver "Vercel solo empaqueta lo que está en `app/`" abajo),
pero se **ejecuta vía GitHub Actions**, que sí puede escribir y hacer commit.
Vercel solo actúa de disparador fiable:

```
cron-job.org (gratis, ping cada 1-2 min)
  → GET /internal/trigger-poll?secret=CRON_SECRET  (Vercel)
    → llama a la API de GitHub: workflow_dispatch de bot-poll.yml
      → GitHub Actions ejecuta bot/commands.py de verdad (lee/escribe la DB, commit+push)
```

Por qué: el `schedule:` de GitHub Actions es **muy poco fiable** a intervalos
de 5 min (medido: media de ~3h de retraso real entre ejecuciones, hasta 6h30).
`workflow_dispatch` vía API, en cambio, dispara casi al instante. `GITHUB_TOKEN`
y `CRON_SECRET` están guardados como env vars en Vercel (nunca expuestos al
pinger externo). Si algún día cron-job.org deja de disparar, revisa ahí primero
antes de sospechar del código.

**Vercel solo empaqueta de forma fiable el directorio del entrypoint
(`backend/app/`).** Cualquier import de un paquete hermano (`ranking/`,
`ingestion/`, `bot/`) se pierde en producción con `ModuleNotFoundError`,
aunque funcione perfecto en local — ya pasó dos veces (`ranking/prices.py` →
se movió a `app/prices.py`; lógica del bot → se copió a `app/bot_*.py`).
**Regla**: si un módulo lo necesita un endpoint de la API, vive en `app/`,
punto. Los scripts de `backend/ranking/` y `bot/` son entrypoints finos que
importan desde `app/` para no duplicar lógica, pero solo se ejecutan vía
GitHub Actions (ahí sí se puede importar cualquier cosa, `sys.path` se
configura a mano en cada script).

**Recharts v3 rompe compatibilidad con `<Scatter>` en ejes categóricos
compartidos.** `Scatter` construye su propia escala a partir del tamaño de
*su propio* array de datos, no del eje compartido con las velas — con pocos
trades sobre muchas velas, todos los marcadores se apilaban al principio del
gráfico. Arreglado usando los hooks reales de v3 (`useXAxisScale`/
`useYAxisScale`) en `CandlestickChart.tsx`. `<Customized>` está deprecado en
v3 (ya no recibe `xAxisMap`/`yAxisMap`) — no usarlo.

## Fuentes de datos (ver README.md para detalle completo)

4 fuentes con fallback cruzado, deduplicadas por `unique_id`: FMP (`fmp_congress`,
en vivo, requiere `FMP_API_KEY` gratis, limitado a page=0 → últimos ~100
disclosures), mirror de House en GitHub (histórico completo), mirror de Senado
en GitHub (muerto desde 2021, solo histórico), CongressInvests (intermitente,
no confirmado). `unitedstates/congress-legislators` enriquece con
partido/estado/comités/bioguide — **ninguna fuente de trades trae el partido**.

## Comandos que se repiten

Desplegar tras cualquier cambio (no hay auto-deploy):

```bash
# Backend (Vercel) — solo si tocaste backend/
cd /d/proyectos/congress-trades-tracker
npx --yes vercel deploy --prod --yes

# Frontend (Netlify) — casi siempre
cd frontend
VITE_API_BASE="https://congress-trades-tracker-api.vercel.app" npm run build
cd ..
netlify deploy --prod
```

Ranking + mejores trades (tarda ~1-2 min si el caché de precios está caliente,
~30 min en frío): `cd backend/ranking && python calculate_rankings.py`. Corre
solo vía `rankings.yml` (diario), pero se puede lanzar a mano con
`gh workflow run rankings.yml --repo acolmenarejo/congress-trades-tracker`.

Antes de tocar `backend/data/congress_trades.db` en local: **siempre
`git pull` primero** — los tres crons (`ingest.yml`, `bot-poll.yml` cada vez
que hay actividad real, `rankings.yml`) la modifican constantemente en remoto.
Un conflicto en ese binario se resuelve con `git checkout --ours` (o `--theirs`
según qué lado quieras conservar) — no se puede hacer merge de un SQLite.

Después de tocar `backend/ingestion/sources/legislators.py` o cualquier
enriquecimiento de `Member`: los campos ya rellenados (`committees`, etc.) no
se refrescan solos porque el código solo rellena si el campo está `NULL`. Para
forzar un refresco: `UPDATE members SET committees = NULL` (o el campo que
toque) y volver a correr `fetch_trades.py`.

## Verificación en local antes de desplegar

Playwright se usa para pruebas de humo del frontend contra datos reales, pero
**nunca debe quedar en `package.json`** — instalar con `--no-save` y/o
`npm uninstall playwright` después. Se ha colado por error varias veces esta
sesión; revisar `git diff frontend/package.json` antes de cada commit si se
usó Playwright.

## Estado a 2026-09-20 (última sesión)

Fases 1-4 completas y en producción. Diagnóstico en curso: el usuario reporta
"sin alertas nuevas desde el jueves" (17 sept). Investigado: **los 3 crons
están sanos** (`ingest.yml` cada ~6h, `bot-poll.yml` cada ~1-2 min vía el
trigger de Vercel, `rankings.yml` diario, todos `success`). El 15 de
septiembre sí se enviaron 7 alertas reales (Josh Gottheimer, verificado en
logs). Desde el 16 de septiembre, los trades nuevos detectados son todos de
miembros fuera de la watchlist (Pfluger, Donalds, Armstrong, Franklin, Taylor)
y ningún ticker vigilado — **no parece un bug, es una semana floja para la
lista de 21 miembros + 7 tickers vigilados actual**. Antes de investigar más
a fondo: confirmar con el usuario si esto encaja con lo que espera, y
considerar si vale la pena ampliar la watchlist o construir el "digest
diario" del backlog (avisa de actividad relevante aunque no haya match
exacto) en vez de seguir cazando un bug que probablemente no existe.

Pendiente de mejora (pedido explícitamente, no empezado): calidad de datos
más allá de lo ya arreglado (bioguide_id, comités, mojibake del guion largo),
y revisión general de mejoras de frontend.

## Alertas técnicas y de directivos (2026-09-26)

- `app/setups.py` + `setups.yml` (diario tras cierre): score 0-100 (acumulación
  tipo Konkorde, momentum, compresión, volumen, flujo del Congreso). Solo se
  alerta **largo con score ≥ 70** (máx. 3/día, 1 por ticker cada 30 días) con
  entrada/objetivo/stop por ATR. Backtest en `backend/setups/backtest.py`
  (necesita pandas, no está en requirements a propósito; caché de precios en
  `backend/setups/.cache/`, gitignorada) → `backtest_report.md`. Resultado:
  ~0,6 señales/semana, +1,5%/operación, positivo todos los años; los cortos
  pierden dinero en todos los niveles, por eso no se alertan. No reajustar
  pesos mirando el backtest sin separar in/out-of-sample.
- `app/insiders.py` + `insiders.yml` (cada 30 min, con `concurrency`): compras
  en mercado abierto (Form 4, código P) de SEC EDGAR. Filtro (2026-10-10, el
  usuario se quejaba de ~7 alertas/día): solo directivos/consejeros personas
  físicas de empresas operativas (fuera accionistas 10% solo, entidades,
  fondos cerrados/ETF/BDC, precio < 5 $, compras en la OPV, filings con > 30
  días de retraso); alerta si la compra sube su posición ≥ 20% (CEO/CFO ≥ 10%)
  y ≥ 100k $, o si ≥ 3 directivos compran en 30 días. Un ticker = un mensaje
  (el cluster se resume en uno). Con los datos de sept-oct: de 98 a ~8 mensajes
  en 2 semanas. SEC exige email en el
  User-Agent → secreto `SEC_USER_AGENT`. Fuera de `bot-poll.yml` a propósito:
  un escaneo tarda minutos y solaparía pushes del SQLite.
- Ambas alertas van a **todos** los suscriptores, no dependen de la watchlist.
  `SetupSignal` guarda cada señal enviada para medir el acierto en vivo:
  `setups.yml` la cierra en cuanto toca objetivo/stop (o a los 20 días), avisa
  por Telegram del resultado, y `/setups/signals` + `SetupSignalsCard` lo
  muestran en el Dashboard.
- La nota se muestra separada: "técnico X/100" (bloques sin Congreso, reescalado
  a 100) + "+N por congresistas" aparte (el usuario no quiere que la ausencia de
  compras del Congreso parezca penalizar). El umbral ≥ 70 sigue aplicándose a la
  nota total, que es lo backtesteado.
- Rupturas (`breakout_at`): base estrecha cerca de máximos + cierre sobre el
  máximo de 10 días con volumen ≥ 1,5x. Backtest (`setups/breakout_report.md`):
  **sin ventaja** fuera de muestra. Por eso solo se avisan para tickers de la
  watchlist y con compras de directivos en 90 días (`breakout_universe`),
  etiquetadas como no probadas. Se guardan en `SetupSignal` con
  `direction="breakout"` para medir su acierto en vivo.
- Polymarket (`app/polymarket.py`, `polymarket.yml` cada hora, rehecho
  2026-10-10): busca **apuestas sospechosas**, no "quién va ganando". Nota
  0-100: tamaño (≥ 10k $), apuesta improbable (precio bajo), se resuelve
  pronto, cartera casi nueva (`/traded` de data-api) y peso sobre la
  liquidez. Se juzga por **posición**, no por operación: agrupa compras
  (desde 2.000 $) por cartera + mercado + resultado y suma la posición entera
  de `/positions`, así una apuesta troceada o acumulada en días cuenta como
  una. Ignora deportes y cripto a corto plazo (regex `SKIP`). Desde
  2026-10-10 solo guarda lo que puede mover una cartera: `mercados` (Fed,
  IPC, aranceles, petróleo, empresas...) y `geopolitica` solo si es
  conflicto (`GEO`: guerra, ataques, bloqueos, Taiwán; un nombre de líder no
  basta). Fuera "otros" (elecciones extranjeras, Nobel, reuniones),
  apuestas a > 60¢ (`MAX_PRICE`) y el % de liquidez en mercados de < 5k $;
  `prune()` limpia filas antiguas que ya no cumplen. El usuario lo pidió así:
  "no me ayuda ni a mis inversiones ni a anticipar una crisis". Telegram
  solo para mercados con nota ≥ 55 y conflictos ≥ 75. Las filas antiguas ("ballenas") tienen `score` NULL y no se
  muestran ni se avisan. No tiene relación con empresas: no usarlo para
  filtrar directivos.

## Resumen diario, macro y tamaño de la DB (2026-10-10)

- `app/digest.py` (2026-10-12): `build(db, chat_id)` es el resumen corto y personal (~700 caracteres: su lista, directivos, señales, macro en una línea, Polymarket solo ≥ 75); `build_full` es el largo y sale con `/resumen completo`. `maybe_send` genera uno por suscriptor. Antes: resumen por Telegram una vez al día pasadas las 07:00 UTC,
  enviado desde `bot/commands.py` (la ejecución frecuente de `bot-poll.yml`,
  porque el `schedule:` de GitHub llega con horas de retraso). También con
  `/resumen`. Secciones: Congreso, directivos, señales abiertas, macro y
  Polymarket (`EXTRA_SECTIONS`).
- `app/macro.py` + `macro.yml` (diario): series de FRED vía su API (secreto
  `FRED_API_KEY`, gratis) y ^MOVE/^VIX de Yahoo en `macro_points`. Sin clave
  usa `fredgraph.csv`, pero ese host bloquea muchos runners de GitHub
  (reset HTTP/2 o lectura colgada; el 2026-10-10 fallaron las 11 series). `/macro` y la página
  Macro solo leen. Lecturas y "qué implica" por reglas fijas habituales del
  mercado (no ajustadas). `notify_changes` avisa por Telegram a todos cuando
  un indicador cambia de estado (normal/vigilar/tensión) o cambia el entorno;
  el estado anterior va en `telegram_state` "macro_status". Los canjes
  (`exchange` del STOCK Act: fusiones, escisiones) no se alertan.
- `app/polymarket_macro.py` (cada hora, dentro de `polymarket.yml`): saca de
  Polymarket la probabilidad de la próxima decisión de la Fed, de otra subida
  este año, de recesión y el reparto del próximo IPC (busca los eventos por
  patrón de título, no por slug: abren uno nuevo por reunión/mes). Se guardan
  como series `PM_*` en `macro_points`; `macro.polymarket_view` las cruza con
  el bono a 2 años y el high yield y avisa si no cuadran (página Macro y
  resumen diario). También trae las mismas preguntas de **Kalshi** (API
  pública sin clave: series KXFEDDECISION, KXFEDHIKE, KXRECSSNBER, KXCPIYOY;
  series `KS_*`) y avisa si difieren ≥ 15 puntos de Polymarket. `polymarket.yml`
  lo lanza también el trigger de Vercel a los minutos 25-26 (el `schedule:`
  llegaba cada 3-9 h); input `hours` para recargar horas pasadas sin Telegram. Unidades: WALCL, WTREGEN y WRESBAL vienen en millones (se
  dividen entre 1000), RRPONTSYD en miles de millones. FRED cuelga las
  peticiones con User-Agent de navegador: no usar uno.
- `app/kalshi_expect.py` (2026-10-10, dentro de `polymarket.yml`): lo que
  Kalshi descuenta y Polymarket no tiene con liquidez: nóminas (y prob. de
  dato negativo), paro vs UNRATE, PIB, IPC mensual, IPC subyacente, PCE,
  tipo de la Fed tras las 2 próximas reuniones, recesión el año que viene,
  S&P a fin de año (y prob. de caída ≥ 10% desde ^GSPC) y colas del WTI
  (> 120 $, < 65 $). Series `KS_*_MED` etc. en `macro_points`; títulos en
  `telegram_state` `kalshi_expect`. `macro.kalshi_view` les pone estado
  (vigilar/tensión) y entran en `notify_changes` y el resumen diario. Las
  operaciones de Kalshi son anónimas y pequeñas (máx. ~20k $ en 72 h): no
  sirven para detectar info privilegiada, no intentarlo. Desde 2026-10-11
  también gasolina y diésel de la semana, OER/vivienda del IPC, IPC
  combinado, reserva estratégica, emergencias PJM, DDR5, gas natural y Brent.
- `app/kalshi_company.py` (2026-10-11, en `polymarket.yml`): mercados de
  Kalshi sobre los KPI y la conferencia de resultados de cada empresa que
  compran congresistas (365 d) o directivos (180 d). Series `KX{T}`,
  `KX{T}A` (tags KPIs/Headcount) y `KXEARNINGSMENTION{T}` (tag Earnings);
  los eventos ya decididos (todo a 99%/1%) se descartan. JSON en
  `telegram_state` `kalshi_company`; `/tickers/{t}/kalshi` y
  `KalshiCompanyCard` en la ficha. "Dato flojo" solo en cifras de
  crecimiento con < 50% de ser positivas: las escalas de Kalshi no están
  centradas en el consenso (usarlas así marcaba a una de cada cuatro).
- `app/kalshi_watch.py`: Telegram si un mercado macro o KPI se mueve ≥ 15
  puntos en 24 h (`previous_price_dollars`), con filtros: no cierra en < 3
  días, ≥ 500 contratos, horquilla ≤ 10 pts, sin gasolina/diésel semanal ni
  apuestas de palabras; 1 aviso por mercado cada 3 días.
- Duplicados (2026-10-11): el trigger de Vercel lanza `polymarket.yml` en los
  minutos 25 y 26; la segunda ejecución esperaba en `concurrency` pero hacía
  checkout del commit con el que se lanzó (DB vieja, sin el "ya avisado") y
  reenviaba avisos. Por eso los workflows que avisan hacen checkout con
  `ref: master`. `bot-poll.yml` tiene `concurrency` y el bot confirma los
  updates a Telegram nada más leerlos (si no, dos ejecuciones contestaban
  /resumen).
- `app/alert_context.py`: contexto común de avisos: noticias de Google News
  RSS (48 h; para empresas solo titulares de negocio, una promo no cuenta),
  impacto alto/medio/bajo, sector de la watchlist, enlaces a la web y
  `split_message` (Telegram corta a 4096 caracteres visibles).
  `kalshi_watch` manda un mensaje por evento (no por escalón; enfriamiento de
  3 días por evento, máx. 4 por ejecución) con qué implica y qué hacer. El
  resumen diario empieza por la watchlist y trae un bloque de liquidez.
- `app/alert_track.py` (2026-10-11, tabla `alert_outcomes`): mide el acierto
  real de lo que dice saber algo. Se registra cada apuesta de Polymarket
  guardada, cada aviso de Kalshi y cada compra de directivos avisada; se
  liquida cuando el mercado resuelve (win/lose) o, en directivos, con la
  rentabilidad a 30/90 días contra SPY. El resumen diario compara aciertos con
  lo que implicaba el precio (una apuesta a 20¢ debe ganar el 20%) y no
  concluye con < 20 casos. Revisar a los 2-3 meses y quitar el aviso que no
  supere al precio. `polymarket.yml` liquida polymarket/kalshi e `insiders.yml`
  los directivos; cada uno hace merge solo de su `source`.
- `app/insider_pattern.py` (2026-10-11): etiqueta cada compra de directivo como
  "atípica" o "de rutina" (Cohen, Malloy y Pomorski 2012, de memoria) usando
  las fechas de sus Form 4 en `data.sec.gov/submissions`: rutina = presentó
  algo en ese mismo mes los 3 años anteriores. Solo etiqueta, no filtra; el
  acierto de cada etiqueta se mide en `alert_outcomes.direction`. Aproximación
  tosca: quien presenta Form 4 cada mes (JPM) sale siempre "rutina".
  `app/edgar_flags.py`: alarma por Telegram si una acción de la watchlist
  presenta NT 10-K/10-Q, 8-K 4.02 (cuentas no fiables), 4.01 (auditor), 1.03
  (quiebra) o 3.01 (puede ser un simple cambio de bolsa, ojo con DPZ dic-2024).
  Corre en `insiders.yml`; estado en `telegram_state` `insiders_flags_sent`;
  se mide como `edgar_flag` (retorno a 30/90 días contra SPY).
- Filings grandes (2026-10-11): Ro Khanna publicó un filing con 128 operaciones y
  llegaron ~97 mensajes de Telegram, uno por operación. `bot_notify.send_alerts`
  agrupa por chat + congresista + filing y, desde `BATCH_MIN_TRADES` (4), manda
  un solo resumen (compras/ventas, las 12 mayores, tickers de la watchlist con ⭐).
- `tools/compact_db.py` (en `rankings.yml`): `price_cache` es WITHOUT ROWID y
  se hace VACUUM si sobra > 10%. La DB bajó de 51 a 37 MB; avisa pasados 80 MB
  (GitHub rechaza ficheros de > 100 MB).
- `app/hyperliquid.py` + `hyperliquid.yml` (2026-12-03, cada 10 min vía el
  trigger de Vercel, `*/15` de respaldo): Telegram cuando una cartera de
  Hyperliquid abre una posición perp ≥ 20 M$ (`HL_MIN_NOTIONAL`, variable del
  repo o input del workflow). No hay endpoint de "todas las posiciones": se
  escanean las carteras del leaderboard público con ≥ 1 M$ (~2.300,
  `clearinghouseState` una a una, ~4 min). Estado en `telegram_state`
  `hyperliquid_positions` (posiciones ≥ 50% del umbral con su tamaño en
  monedas): avisa si es nueva o crece ≥ 50% en monedas; subir solo por precio
  no avisa. La primera ejecución solo registra. Máx. 3 carteras por ejecución,
  un mensaje por cartera. "Casi sin historial" = volumen histórico < 3x la
  posición. Las etiquetas de X ("insider de Trump") no salen de la API.
- Columnas nuevas en tablas existentes: añadirlas a `database._ADDED_COLUMNS`
  (SQLite no las crea con `create_all`).

## Backlog (ver README.md para la lista completa)

Notas rápidas de lo no implementado: comparativa
demócratas/republicanos más allá del gráfico de compra/venta, simulador
"qué hubiera pasado si copio a X", detección de trades inusuales cruzando
calendario legislativo, heatmap por sector. (Discord/email descartado por el usuario.)
