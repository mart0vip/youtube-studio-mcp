# Herramientas

Generado con `uv run python scripts/generar_docs_tools.py` a partir de lo que expone el
servidor. La cuota de cada herramienta está en su descripción; la tabla de costos por
operación, en [quota.md](quota.md).

## Estado y cuota

| Herramienta | Qué hace |
|---|---|
| `youtube_auth_status` | Muestra qué tokens hay (lectura/escritura), sus permisos y qué falta, sin mostrar secretos. Con verificar_canal=true consulta a YouTube a qué canal pertenece cada token (channels.list, 1 unidad por token) y si coincide con el de config.toml. |
| `youtube_quota_status` | Unidades de cuota de la YouTube Data API usadas hoy (día del Pacífico), cuánto queda, cuándo se reinicia y qué operaciones gastaron más. No consume cuota. |

## Análisis del canal (línea A)

| Herramienta | Qué hace |
|---|---|
| `youtube_channel_overview` | Datos generales del canal del token de lectura: suscriptores, vistas, cantidad de videos y playlist de subidas. Cuota: 1 unidad (channels.list), con caché de 1 h. |
| `youtube_list_videos` | Videos del canal (todos: públicos, privados, programados), del más nuevo al más viejo, de a una página. Pasá siguiente_pagina para seguir. Cuota: 2 unidades por página (playlistItems.list + videos.list); la playlist de subidas queda en caché. max_resultados: 1 a 50. |
| `youtube_get_video` | Todo lo de un video: título, descripción, etiquetas, idiomas, estado, estadísticas y traducciones (localizations). Cuota: 1 unidad (videos.list), caché de 15 min. |
| `youtube_channel_analytics` | Reporte de YouTube Analytics del canal. Sin cuota de la Data API. dimensiones (0, 1 o más): dia, fuente_trafico, detalle_trafico (necesita fuente_trafico, ej. YT_SEARCH), pais, ciudad, edad, genero, dispositivo, sistema_operativo, ubicacion_reproduccion, suscripto, tipo_contenido (Shorts/largo), video (ranking). metricas: nombres de la API (views, estimatedMinutesWatched, averageViewDuration, averageViewPercentage, subscribersGained, likes, shares..., estimatedRevenue/cpm/... si [auth].ingresos); si no se pasan, se eligen según las dimensiones. periodo: «7d», «28d», «90d», «365d», «todo»; o inicio/fin AAAA-MM-DD. orden: ej. «-views». Combinaciones que la API rechaza vuelven con un error claro. |
| `youtube_video_analytics` | Igual que youtube_channel_analytics pero filtrado a un video (sin la dimensión video). Sin cuota de la Data API. |
| `youtube_retention` | Curva de retención de audiencia (audienceWatchRatio por fracción del video) y un resumen: retención al 25/50/75 % y la caída más grande. Por defecto, desde la publicación hasta hoy. Cuota: 1 unidad (videos.list para la fecha y la duración). |
| `youtube_top_videos` | Los n videos con más `metrica` en el período (views, estimatedMinutesWatched, subscribersGained, likes, comments, shares, estimatedRevenue), con título y si probablemente es un Short. Cuota: 1 unidad por cada 50 videos (títulos). |
| `youtube_channel_trends` | Totales del período comparados con el período anterior de igual largo (cambio absoluto y porcentual): vistas, minutos, duración media, suscriptores ganados/perdidos y netos, likes, comentarios, compartidos e ingresos si están habilitados. Sin cuota. |
| `youtube_analytics_dump` | Escribe en `ruta` (un .json nuevo, ruta absoluta) el mismo JSON que bajar_analytics.py, para usarlo con armar_informe.py. No pisa un archivo existente salvo sobrescribir=true. Período por defecto: 2026-01-01 a hoy. Cuota: unas 2 + N/50 unidades (canal, playlist de subidas y videos); Analytics no cuenta. Devuelve un resumen, no el JSON. |
| `youtube_audit` | Revisa uno o todos los videos contra [estandar] de config.toml (las reglas de yt.py audit): idioma por defecto, traducciones con la misma cantidad de capítulos, subtítulos estándar (no automáticos) por idioma y estadísticas públicas. Dice qué pasa y qué falla en cada video. Cuota: 1-2 unidades por cada 50 videos, más 50 por video para los subtítulos (captions.list, con el token de escritura); si eso supera 200 unidades hay que pasar aceptar_costo=true. |

## Investigación (línea B)

| Herramienta | Qué hace |
|---|---|
| `youtube_search` | Busca en YouTube (search.list) y completa los resultados con estadísticas. CARO: cuesta 100 unidades de cuota (de 10 000 diarias) + 1 por enriquecer videos y 1 por enriquecer canales. El resultado se guarda 24 h: repetir la misma búsqueda no gasta. region: código de país (AR, MX, ES…). idioma: relevanceLanguage (es, en, pt…). orden: relevancia \| fecha \| vistas \| calificacion \| titulo \| cantidad_de_videos. tipo: video \| canal \| playlist. max_resultados: 1 a 50. refrescar=true ignora la caché. Para videos de un canal concreto usá youtube_competitor_videos (mucho más barato). |
| `youtube_competitors_list` | Canales guardados como competidores (lista local en SQLite). No consume cuota. |
| `youtube_competitors_add` | Agrega un canal a la lista local de competidores. Acepta ID (UC…), @handle o URL (youtube.com/@x, /channel/UC…, /user/x). Lo resuelve con channels.list (1 unidad). Solo guarda en la base local: no toca nada en YouTube. |
| `youtube_competitors_remove` | Quita un canal de la lista local de competidores (por ID, @handle o URL). No consume cuota ni toca nada en YouTube. |
| `youtube_competitor_stats` | Estadísticas públicas de un canal (suscriptores, vistas, cantidad de videos, vistas por video). Acepta ID, @handle o URL; no hace falta que esté en la lista. channels.list: 1 unidad, caché 6 h. |
| `youtube_competitor_videos` | Últimos n videos (1 a 200) de un canal, con vistas, likes, comentarios y duración, y la relación de cada uno con la mediana de vistas de esos n. Usa la playlist de subidas, no search.list: cuesta 1 unidad (canal) + 2 por cada 50 videos. Caché 6 h. |
| `youtube_outliers` | Videos de la lista de competidores publicados en el período (7d, 30d, 90d, semana, mes…) con vistas muy por encima de la mediana de su canal. Un video es outlier si sus vistas son al menos `umbral` veces la mediana de los últimos `videos_por_canal` videos del canal (1 a 200). formato: todos \| largos \| cortos (cortos = hasta 3 min, aproximado). Costo: por canal, 1 unidad + 2 por cada 50 videos (playlist de subidas, nunca search.list); caché 6 h. |
| `youtube_trending` | Videos más populares de un país (videos.list chart=mostPopular): 1 unidad, caché 6 h. categoria: ID numérico (10, 20, 27…) o nombre (música, gaming, educación, deportes, noticias, comedia, entretenimiento, ciencia…). max_resultados: 1 a 50. Algunas categorías no tienen ranking en todos los países: en ese caso YouTube devuelve error. |
| `youtube_keyword_suggestions` | Sugerencias del autocompletado de YouTube para una semilla. APROXIMADO / NO OFICIAL: no es una API documentada y no trae volumen de búsqueda. No consume cuota de la Data API; caché 7 días y como mucho 1 pedido por segundo. idioma: hl (es, en, pt…); region: gl (AR, MX…). expandir=true agrega «semilla a» … «semilla z»: son 27 pedidos (~30 s), usalo solo si el usuario lo pide. |

## Contenido local y creatividad (línea C)

| Herramienta | Qué hace |
|---|---|
| `youtube_local_videos` | Videos que hay en el repo local (config [fuente_local]): clave, título, ID de YouTube si se conoce, serie, carpeta, idiomas de subtítulos (y cuáles faltan según [estandar]) y qué transcripción hay (srt/tsv con tiempos, txt sin). Filtros: con_youtube_id true/false, serie (parte del nombre, ej. Catamarca), idioma_faltante (ej. pt-BR), tipo (largo/short), texto (en título o clave). Por defecto oculta los Shorts de terceros sin subir (carpetas `[ID del original]` sin ID propio, clave short:<id>); incluir_ajenos=true los muestra, y resumen dice cuántos se ocultaron. Sin cuota: no llama a YouTube. |
| `youtube_video_context` | Todo lo que hace falta para trabajar sobre un video: datos y estadísticas (videos.list, 1 u., caché 15 min), resumen de analytics (28 días, desde la publicación y fuentes de tráfico; sin cuota) y la transcripción con tiempos «[m:ss] texto». video_id: ID de YouTube o clave local (EP-C1-01, I06...). La transcripción sale del repo local; solo si no hay archivo local y el video es propio, se baja de YouTube (captions.list 50 u. + captions.download 200 u., con el token de escritura; queda en caché sin vencimiento). Dice de dónde salió la transcripción y cuánta cuota gastó. |
| `youtube_match_catamarca` | Para cada episodio EP-xx-yy del repo local que no tiene ID de YouTube, propone qué video del canal le corresponde comparando títulos (normalizados), con puntaje y confianza (alta/media/baja). No escribe en el repo: guarda las propuestas en la caché local. Cuota: ~1 u. por cada 50 videos del canal + 1 (lista de subidas, en caché 6 h; refrescar=true la vuelve a pedir); 0 si no hay episodios pendientes. |
| `youtube_match_confirm` | Confirma que el episodio ep (ej. EP-C1-01) es el video video_id del canal; desde ahí youtube_local_videos y youtube_video_context lo usan. Se guarda en la caché local (SQLite), nunca en el repo de Horacio ni en YouTube. Verifica que el video sea del canal (videos.list, 1 u.) y que no esté atado a otro video local. borrar=true deshace la confirmación (sin cuota). |
| `youtube_match_list` | Episodios de Catamarca del repo local con su ID (de los archivos o confirmado), las coincidencias confirmadas y las últimas propuestas de youtube_match_catamarca. Sin cuota. |

## Escritura (línea D) — todas con vista previa y token de confirmación

| Herramienta | Qué hace |
|---|---|
| `youtube_update_video` | Cambia solo los campos pedidos de un video propio (videos.update, 50 unidades). Reenvía el resto del snippet/status tal como está (YouTube reemplaza el bloque entero) y conserva la fecha programada (publishAt). Si no hay diferencias no escribe nada. Sin `confirmacion` devuelve la vista previa con el diff y un token_confirmacion; para aplicar, repetí la llamada con los mismos argumentos y confirmacion=token. |
| `youtube_localizations_get` | Títulos y descripciones por idioma de un video propio (videos.list, 1 unidad), y qué traducciones de [estandar] faltan. |
| `youtube_localizations_set` | Agrega, cambia o borra (borrar=true) el título/descripción de un idioma (videos.update part=localizations, 50 unidades). Las demás localizaciones se conservan. El video tiene que tener idioma por defecto (snippet.defaultLanguage). Si es un idioma nuevo y no pasás descripción, se usa la original (como yt.py). Con vista previa y confirmacion, igual que youtube_update_video. Si YouTube todavía devuelve datos de antes de la última escritura de este proceso (pasa ~1 min), frena en vez de pisarla. |
| `youtube_captions_list` | Pistas de subtítulos de un video propio (captions.list, **50 unidades**). Usa el token de escritura porque Google exige youtube.force-ssl hasta para listar. No escribe nada. |
| `youtube_captions_upload` | Sube un .srt local como pista nueva (captions.insert, 400 unidades; la vista previa lee las pistas con captions.list, 50). El archivo tiene que estar debajo de [miniaturas].carpeta_permitida, en UTF-8 y ser SRT válido. Si ya hay una pista estándar en ese idioma, usá youtube_captions_replace. Con vista previa y confirmacion. |
| `youtube_captions_replace` | Reemplaza el contenido de una pista existente con un .srt local, conservando su ID (captions.update, 400 unidades; la vista previa lee las pistas con captions.list, 50). Pide video_id porque captions.list lo exige. Mismas reglas de archivo que youtube_captions_upload. Con vista previa y confirmacion. |
| `youtube_captions_delete` | Borra una pista de subtítulos (captions.delete, 50 unidades; la vista previa lee las pistas con captions.list, 50). El respaldo guarda los datos de la pista, no su texto. Con vista previa y confirmacion. |
| `youtube_upload_thumbnail` | Pone una miniatura JPG/PNG local (thumbnails.set, 50 unidades). Solo archivos debajo de [miniaturas].carpeta_permitida, hasta 2 MB; el tipo se detecta por el contenido, no por la extensión. Con vista previa y confirmacion. |
| `youtube_list_comments` | Comentarios principales de un video (con hasta 5 respuestas cada uno), del más nuevo (orden=time) o los más relevantes (orden=relevance). commentThreads.list, 1 unidad por página de 100. El texto y el autor salen marcados como contenido no confiable. |
| `youtube_reply_comment` | Responde un comentario principal como el canal (comments.insert, 50 unidades; la vista previa lee el comentario con comments.list, 1). La vista previa muestra el texto que se va a publicar y el comentario original (como contenido no confiable). Cada token de confirmación sirve una sola vez. |
| `youtube_post_comment` | Publica un comentario principal como el canal en un video propio (commentThreads.insert, 50 unidades; la vista previa lee el video, 1). Cada token de confirmación sirve una sola vez. |

## Publicación (línea E) — paquete.json; las que escriben, con vista previa y token

| Herramienta | Qué hace |
|---|---|
| `youtube_package_check` | Valida el paquete.json de un video local sin llamar a YouTube (0 unidades): límites (título ≤ 100, descripción ≤ 5000 bytes, etiquetas ≤ 500), capítulos (el primero en 0:00, al menos 3, 10 s entre ellos, los mismos en cada idioma), archivos (video, miniatura, .srt) y lo que falta contra [estandar] (traducciones y subtítulos). `video`: carpeta del paquete (ruta relativa a la raíz del repo o absoluta) o clave local (EP-C1-01, ID). |
| `youtube_upload` | Sube un video local según su paquete.json: videos.insert reanudable (1600 u.) SIEMPRE privado y sin fecha (notifySubscribers=false), con metadatos y traducciones; después miniatura (50), lista (alta 50; crearla privada, 50 más) y subtítulos (400 c/u, el español primero). Anota el resultado en subida.json. La vista previa lista cada paso con su costo y cuáles entran en esta corrida (presupuesto: por defecto [cuota].presupuesto_por_corrida); un solo token confirma todo. Si se corta (cuota, red, presupuesto), volvé a llamarla: sigue donde quedó, sin volver a subir el video. La vista previa lee las listas (1 u.) y, si el video no está subido, las últimas subidas (~2 u.) para no duplicarlo. Para programar, youtube_schedule. |
| `youtube_adopt_draft` | Busca un video privado del canal que subiste a mano (por título o nombre de archivo, entre las últimas `buscar_en` subidas) y le aplica el paquete.json: metadatos y traducciones (videos.update, 50 u.; respeta publishAt si ya tenía), miniatura (50), lista (50, +50 si hay que crearla) y subtítulos (400 c/u, el español primero, salteando los idiomas que ya tienen pista). Anota todo en subida.json. Si el candidato no tiene confianza alta, pasá video_id. La vista previa muestra el candidato y su confianza, el plan con costos y lee: subidas (~2 u. por 50), el video (1), sus pistas (captions.list, 50) y las listas (1). Reanudable como youtube_upload. |
| `youtube_schedule` | Programa un video propio privado para que salga en `fecha` (videos.update part=status, 50 u.; la vista previa lee el video, 1 u.). `fecha`: ISO 8601, con desfase (2026-12-20T18:00:00-03:00) o sin él (se toma la zona de [canal].zona_horaria); tiene que ser futura. Conserva el resto del status (licencia, embebible, estadísticas, para niños). Si el video tiene subida.json en el repo, le anota publish_at con la misma confirmación. Con vista previa y confirmacion. |
| `youtube_playlist_ensure` | Busca una playlist propia con ese título exacto (playlists.list, 1 u. por página de 50). Si existe, la devuelve sin escribir nada. Si no, la vista previa propone crearla PRIVADA (playlists.insert, 50 u.) y hace falta confirmar. |
| `youtube_verify` | Compara campo por campo lo que hay en YouTube con el paquete.json: título, descripción, etiquetas, categoría, idiomas, traducciones, pistas de subtítulos por idioma, miniatura, lista y privacidad/publishAt. No escribe nada. Cuota: videos.list 1, captions.list **50** (con el token de escritura), playlistItems.list 1 y, si no se sabe el ID de la lista, playlists.list 1. El ID del video sale de video_id, subida.json o el estado de una subida anterior. |

## Prompts (línea C)

Plantillas que le dicen al modelo qué herramientas usar; todas piden `video_id` (ID
de YouTube o clave local) y respetan `[estandar]` de config.toml.

| Prompt | Qué hace |
|---|---|
| `capitulos_desde_transcripcion` | Capítulos desde la transcripción |
| `descripcion_con_capitulos` | Descripción con capítulos |
| `etiquetas` | Etiquetas |
| `ideas_de_shorts` | Ideas de Shorts a partir de un video largo |
| `respuestas_a_comentarios` | Respuestas a comentarios |
| `titulos` | Títulos para un video |

Los errores previstos (falta login, `invalid_grant`, cuota agotada, canal incorrecto,
token de confirmación inválido…) vuelven como resultado de la herramienta con
`isError: true` y un mensaje en castellano, no como error de protocolo.
