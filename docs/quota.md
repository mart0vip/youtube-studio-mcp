# Cuota de la YouTube Data API

Google da **10 000 unidades por día** por proyecto de Google Cloud. El día va de medianoche a
medianoche **hora del Pacífico** (`America/Los_Angeles`): en Argentina se reinicia a las 05:00
mientras allá rige el horario de invierno (PST) y a las 04:00 con el de verano (PDT).

## Costos (`src/youtube_studio_mcp/quota.py`)

| Operación | Unidades |
|---|---|
| lecturas (`*.list`) | 1 |
| `search.list` | 100 |
| `videos.update`, `playlists.insert`, `playlistItems.insert`, `commentThreads.insert` | 50 |
| `comments.insert`, `playlists.update`, `playlistItems.update/delete`, `captions.delete`, `videos.delete` | 50 |
| `thumbnails.set` | 50 |
| `captions.insert` / `captions.update` | 400 |
| `captions.download` | 200 |
| `videos.insert` | 1600 |
| YouTube Analytics API (`analytics.*`) | 0 (no usa cuota de la Data API) |

Una escritura que no esté en la tabla **no sale**: el cliente falla antes de mandar el pedido y
pide agregarla a `COSTOS`.

## Contador diario

- Cada pedido a la Data API se descuenta **cuando Google responde**, aunque falle (Google cobra
  igual). Un error de red antes de llegar no se cuenta.
- Se guarda en SQLite (`[cache].ruta`, por defecto `secrets/cache.sqlite`), tabla `cuota_uso`,
  por día del Pacífico y por operación.
- Al pasar el **80 %** (`[cuota].aviso`) `youtube_quota_status` devuelve `aviso: true` y un
  mensaje.
- **Es una estimación local**: solo cuenta lo que pasó por este servidor. Si otros scripts (por
  ejemplo los `subir*.py`) usan el mismo proyecto de Google Cloud, el uso real es mayor. El
  número oficial está en la consola: **APIs y servicios → YouTube Data API v3 → Cuotas**.

## Escrituras: presupuesto y freno

Toda escritura pasa por `safety.py`:

1. Sin `confirmacion` devuelve una **vista previa**: diff antes → después, costo estimado y un
   `token_confirmacion` firmado, atado a ese diff exacto y válido por 15 minutos.
2. Con `confirmacion` (el token de la vista previa), antes de tocar nada:
   - si el token no corresponde a este diff, venció o es de otro proceso del servidor, no
     arranca (hay que pedir una vista previa nueva);
   - si el costo estimado supera lo que queda en el contador local, no arranca;
   - si supera el **presupuesto por corrida** (`[cuota].presupuesto_por_corrida`, 9600 por
     defecto), no arranca;
   - comprueba que el token sea del canal de `config.toml` (guarda de canal, 1 unidad la
     primera vez).
3. Durante la corrida, cada llamada descuenta del presupuesto; si Google responde
   `quotaExceeded`, **la corrida se frena ahí** y no se reintenta nada.

## Herramientas

- `youtube_quota_status`: usadas, restantes, porcentaje, aviso, hora de reinicio (Pacífico y
  local) y detalle por operación. No consume cuota.

## Cómo ahorrar

- La caché (`cache.py`) guarda respuestas con vencimiento por tipo: búsquedas 24 h,
  autocompletado 7 días, analytics de días cerrados sin vencimiento, etc.
- `search.list` cuesta 100: preferí listar videos de canales conocidos (1 unidad por página).
