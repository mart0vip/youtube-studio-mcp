# Herramientas

| Herramienta | Qué hace | Cuota |
|---|---|---|
| `youtube_auth_status` | Estado de los tokens `lectura`/`escritura`: si existen, permisos del archivo, scopes que tienen y cuáles faltan o sobran, token legado, próximos pasos. Nunca muestra secretos. Con `verificar_canal: true` consulta a qué canal pertenece cada token y si coincide con `config.toml`. | 0 (1 por token con `verificar_canal`) |
| `youtube_quota_status` | Unidades usadas hoy (día del Pacífico), restantes, aviso al 80 %, hora de reinicio y detalle por operación. | 0 |

Las demás herramientas (análisis, investigación, contenido local, escritura y publicación) se
agregan por líneas de trabajo; ver [PLAN.md](PLAN.md) §7.

Los errores previstos (falta login, `invalid_grant`, cuota agotada, canal incorrecto…) vuelven
como resultado de la herramienta con `isError: true` y un mensaje en castellano, no como error
de protocolo.
