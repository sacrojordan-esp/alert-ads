# alert-ads

Un vigilante de solo lectura para paneles de publicidad. Consulta el panel que ya
tienes, evalúa tus propios umbrales sobre él y manda una alerta por Telegram en el
momento en que una campaña empieza a quemar plata — o deja de producirla.

Sin SDK que integrar, sin panel que reemplazar, sin acceso a la API de la plataforma
publicitaria. Si un número se ve en una pantalla, esto lo puede vigilar.

---

## El problema

Los presupuestos de publicidad no fallan haciendo ruido. Una campaña se pasa de su
costo por resultado un viernes a la noche, nadie abre el panel hasta el lunes, y el
margen de la semana ya no está. El dato estuvo ahí todo el tiempo — el panel lo tenía.
Lo que faltaba era alguien mirándolo cada cinco minutos y avisándole a la persona
correcta cuando algo cruzaba una línea.

Este proyecto hace exactamente eso: es la persona que mira el panel cada cinco minutos,
para que tu equipo mire solo cuando hay algo que hacer.

## Qué hace

1. Trae la tabla de campañas del panel según un horario (por defecto: cada 5 minutos).
2. Interpreta cada fila de campaña: costo por resultado, ROAS, moneda, estado
   activa/inactiva.
3. Los evalúa contra **tus** umbrales, por campaña, desde un archivo de configuración.
4. Manda un mensaje de Telegram con el nombre de la campaña, la métrica y el valor real.
5. Recuerda qué ya te dijo, para no decírtelo de nuevo.

## Por qué no es "solo un bot de Telegram"

La mayoría de los scripts de alertas funcionan una vez y quedan silenciados en una
semana. Cuatro cosas marcan la diferencia entre una demo y algo que alguien deja
instalado seis meses:

**1. Un conector, no una integración.** Lee la página renderizada del panel. Eso
significa que funciona con el panel que ya pagas o que ya construiste, incluidos los que
no tienen API, ni webhooks, ni exportación.

**2. Reglas que son del operador, no del código.** Los umbrales viven en YAML. Un
cliente pasa de "avisame si supera 60 soles" a "si supera 45" sin redeploy y sin tocar
Python.

**3. Anti-ruido, en tres partes.** Acá está la ingeniería de verdad:

- Dispara cuando un incidente **empieza**, no en cada consulta.
- Repite un recordatorio con su propia cadencia (por defecto cada hora), no cada cinco
  minutos.
- Se queda callado una vez resuelto, y no vuelve a alertar mientras el valor oscila
  alrededor del umbral — eso es histéresis, y es lo que mantiene creíbles las alertas.

**4. Estado que sobrevive a los reinicios.** Los incidentes se persisten en SQLite y se
vuelven a cargar en la máquina de estados al arrancar, así que reiniciar el proceso
nunca re-dispara todo lo que ya diste por visto. Cada escritura es un
compare-and-swap, así que una vista en memoria vieja no puede pisar en silencio un
incidente más nuevo.

Esas mismas cuatro partes son lo que lo vuelve reutilizable en otro lado — ver
[Reutilizarlo para otros paneles](#reutilizarlo-para-otros-paneles).

## Puesta en marcha

### Docker (recomendado)

```bash
cd alert-monitor
cp .env.example .env          # después completa TL_TOKEN y CHAT_ID
cp config.example.yaml config.yaml   # después ajusta target.url y tus umbrales
docker compose up -d --build
```

El contenedor es stateless: `config.yaml` se monta como solo lectura, el estado vive en
`./data/monitor.db`, y `restart: unless-stopped` lo levanta de nuevo después de un
reinicio del host.

> **¿Lo corres al lado del panel en el mismo host?** Dentro del contenedor, `localhost`
> es el contenedor mismo. Apunta `target.url` al gateway de la red de Docker
> (`http://172.17.0.1:5001/`). Eso además sobrevive a los cambios de IP pública del
> host, que es la falla que una vez dejó a este monitor muerto en silencio.

### En local, sin Docker

```bash
cd alert-monitor
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env
cp config.example.yaml config.yaml
.venv/bin/python main.py
```

**Modo demo.** Si `TL_TOKEN` / `CHAT_ID` no están definidos, cada mensaje se registra en
el log en lugar de enviarse y se trata como entregado. Puedes ejercitar todo el circuito
sin un bot.

**Modo de una sola pasada.** `fetch_eval_notify.py` ejecuta una única pasada de
consultar-evaluar-notificar y termina — sirve para cron, o para probar un cambio de
configuración.

## Configuración

Todo vive en `config.yaml` (ignorado por git; `config.example.yaml` es la plantilla
versionada). Los secretos nunca están ahí — solo los *nombres* de las variables de
entorno que los contienen.

| Clave | Qué controla |
| --- | --- |
| `target.url`, `target.source.html_url` | URL base del panel y el fragmento HTML que contiene la tabla |
| `poll_interval_minutes`, `jitter_seconds` | Cadencia, más una dispersión aleatoria para que las instancias no se sincronicen |
| `http.timeout_seconds`, `retries`, `backoff_base_seconds` | Timeout de la consulta y backoff exponencial |
| `telegram.bot_token_env`, `chat_id_env` | **Nombres** de las variables de entorno que contienen el token del bot y el chat id |
| `rules.default` | Umbrales y direcciones por defecto de `cost_result_pen` y `roas` |
| `rules.campaigns` | Overrides por campaña, combinados sobre los valores por defecto, métrica por métrica |
| `rules.reminder_interval_minutes` | Cada cuánto se repite el recordatorio mientras un incidente sigue vivo |
| `rules.resolve_factor` | Banda de histéresis que decide cuándo un incidente se considera resuelto |

Los umbrales se validan al arrancar y el proceso termina con código `2` si la
configuración está mal, en lugar de correr a medio configurar.

## Cómo se ejecuta una consulta

```
fetch ──parse──normalize──store──evaluate──transition──notify──persist
```

| Módulo | Responsabilidad |
| --- | --- |
| `scheduler.py` | Programación por intervalo, jitter, ejecución única, gracia por misfire, aislamiento de excepciones por consulta |
| `fetcher.py` | GET HTTP con timeout, reintentos acotados, backoff exponencial |
| `parser.py` | Cabecera de dos filas y recorrido de grilla con `rowspan` hasta una fila por campaña |
| `normalizer.py` | Parseo de decimales con coma, marcado de moneda, conversión a costo por resultado y ROAS |
| `rules.py` | Resolución de la regla efectiva, clasificación de umbrales, banda de histéresis |
| `fsm.py` | Máquina de estados pura: `OK` → `FIRED` (→ recordatorio) → `OK` |
| `store.py` | Snapshots en SQLite, consultas fallidas, estado de incidentes con compare-and-swap |
| `notifier.py` | Envío a Telegram con reintento; una respuesta de la API que acepta pero rechaza no se reintenta |
| `config.py` | Carga y validación de YAML, fail-fast |
| `main.py` | Cableado, manejo de señales, modo demo |

Comportamiento que conviene saber:

- **Una consulta fallida no evalúa nada.** Se registra la falla y se deja intacto el
  último estado conocido de los incidentes. El sistema nunca inventa datos.
- **Un envío fallido no avanza el reloj del recordatorio**, así que la siguiente
  consulta lo reintenta.
- **La resolución es silenciosa a propósito** — te avisan cuando algo se rompe, no
  cuando se recupera.
- **Las campañas inactivas nunca alertan**, y un ROAS de exactamente `0` se trata como
  dato faltante en lugar de como una caída catastrófica.

## Reutilizarlo para otros paneles

El motor no sabe nada de publicidad. Sabe de *valores que cruzan umbrales y personas que
necesitan enterarse*. Cambia el conector y las reglas, y es otro producto:

| Si el cliente tiene… | Se convierte en… |
| --- | --- |
| un panel de e-commerce | aviso cuando el stock baja de X o el margen se derrumba |
| un panel de facturación | aviso cuando la cobranza del día viene por debajo de lo esperado |
| una API de uptime o métricas | aviso cuando un servicio deja de responder o sube la latencia |
| un portal de licitaciones | aviso cuando aparece una oportunidad que coincide con un perfil |
| una planilla o reporte de proyección | aviso cuando un número se sale de su rango esperado |
| un panel de anuncios | aviso de costo por resultado y ROAS — lo que ya viene incluido |

## Tests

```bash
cd alert-monitor && python -m pytest -q
```

77 tests en 7 archivos, escritos desde el comportamiento. Fijan las partes que son
fáciles de equivocar en silencio: disparar una sola vez, la cadencia de recordatorios,
la histéresis, el cierre silencioso, la ausencia de `FIRED` duplicado después de un
reinicio, el compare-and-swap en alta/actualización/rechazo por dato viejo, la
combinación de overrides por campaña, la validación fail-fast, la propagación de cuenta
por `rowspan`, la conversión de moneda mixta, y el reintento de Telegram frente al no
reintento cuando la API responde con rechazo.

## Limitaciones conocidas

Son reales y vale la pena decirlas de frente:

- **Depende del markup renderizado del panel.** Si el proveedor rehace la tabla, hay que
  reajustar el conector. Eso es mantenimiento, no una rotura.
- **No hay alerta de liveness.** Si el monitor deja de poder leer datos, no dice nada —
  el silencio es ambiguo. Es la funcionalidad faltante más importante, y la más barata
  de agregar: alertar por ausencia de datos.
- **La conversión de moneda usa una tasa fija**, no una fuente en vivo, así que las
  cifras de costo entre monedas son aproximadas.
- **El fixture sintético de tests va detrás del markup vivo.** Las dos diferencias de
  markup conocidas están resueltas en el código, pero la pasada de punta a punta contra
  un target real es un paso manual, no un test automatizado.
- **Las alertas son solo por Telegram**, y la entrega es de mejor esfuerzo con
  reintentos, no una cola garantizada.
- **No reporta ni visualiza nada.** Vigila lo que ya tienes; no reemplaza un panel.

## Estructura

```
alert-monitor/          el servicio: módulos Python planos, Dockerfile, compose, tests
openspec/changes/       la especificación contra la que se construyó el servicio
```

El servicio se especificó antes de escribirse — criterios de aceptación, decisiones de
diseño y desglose de tareas viven bajo `openspec/`, y por eso el comportamiento de
arriba se puede describir con precisión en lugar de a grandes rasgos.
