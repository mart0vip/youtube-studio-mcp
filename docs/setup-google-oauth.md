# Configurar Google OAuth

El servidor usa **tu propio** cliente OAuth de Google Cloud. Las credenciales y los tokens quedan
en tu máquina (`secrets/`, que está en `.gitignore`).

## 1. Proyecto de Google Cloud

En <https://console.cloud.google.com/> creá un proyecto (o usá uno dedicado a YouTube).

## 2. Habilitar las APIs

En **APIs y servicios → Biblioteca**, habilitá:

- **YouTube Data API v3**
- **YouTube Analytics API**

## 3. Pantalla de consentimiento (Google Auth Platform)

1. **Branding**: nombre de la app (por ejemplo "youtube-studio-mcp personal") y tu mail.
2. **Audience / Público**: tipo **External** (Externo).
3. **Data access / Acceso a datos**: no hace falta cargar los scopes a mano; los pide el login.

### Pasar la app a "En producción" (importante)

Mientras la app está en **Testing**, Google entrega refresh tokens que **vencen a los 7 días**:
cada semana tendrías que volver a loguearte (el síntoma es un `invalid_grant`).

En **Audience → Publishing status** tocá **Publish app** para pasarla a **In production**.
No hace falta mandarla a verificación para uso personal.

### El aviso de "app no verificada" es esperable

Como los permisos de YouTube son sensibles y la app no está verificada, al loguearte Google
muestra **"Google no verificó esta app"**. Para uso personal es normal: tocá **Configuración
avanzada → Ir a <nombre de la app> (no seguro)** y seguí. Una app sin verificar admite hasta 100
usuarios, más que suficiente para esto.

## 4. Crear el cliente OAuth

En **Clients / Clientes → Create client**, tipo **Desktop app** (App de escritorio).
Descargá el JSON y guardalo como:

```bash
mkdir -p secrets
mv ~/Downloads/client_secret_*.json secrets/client_secret.json
chmod 600 secrets/client_secret.json
```

## 5. Configuración local

```bash
cp config.example.toml config.toml   # config.toml está en .gitignore
```

Revisá `[canal].id` (la guarda de canal compara contra este valor antes de escribir) y
`[auth].ingresos` (si es `true`, los dos perfiles también piden
`yt-analytics-monetary.readonly`).

## 6. Loguearse (dos perfiles)

```bash
uv run youtube-studio-auth lectura     # youtube.readonly + yt-analytics(.monetary).readonly
uv run youtube-studio-auth escritura   # youtube.force-ssl + analytics
uv run youtube-studio-auth estado      # qué tokens hay, permisos y scopes (sin mostrar secretos)
```

Cada login abre el navegador, levanta un servidor local en `127.0.0.1` (puerto libre al azar;
los clientes de escritorio de Google aceptan cualquier puerto de loopback), espera un único
callback válido con el `state` correcto y se cierra. Ignora cualquier otro pedido (favicon,
rutas ajenas, `state` distinto). Usa PKCE (S256). Los tokens quedan en
`secrets/token-lectura.json` y `secrets/token-escritura.json` con permisos `600`.

Opciones: `--puerto N` para fijar el puerto y `--sin-navegador` para abrir la URL a mano.

**Nunca se pide el permiso `youtube` completo.** `youtube.force-ssl` alcanza para todo lo que
escribe este servidor (metadatos, miniaturas, subtítulos, comentarios, playlists).

## 7. Si venís del servidor original (`secrets/token.json`)

El `token.json` del servidor original pedía `youtube` completo + `force-ssl` + `readonly` +
analytics. La migración decide el perfil solo por los scopes guardados:

```bash
uv run youtube-studio-auth migrar             # vista previa: no escribe nada
uv run youtube-studio-auth migrar --aplicar   # copia al perfil que corresponda (permisos 600)
```

- Un token que puede escribir (`youtube` o `youtube.force-ssl`) va a **escritura**; nunca se usa
  como lectura.
- Un token solo de lectura (`youtube.readonly`) va a **lectura**.
- No pisa un token de perfil existente (salvo `--forzar`) y **no borra** el `token.json`: borralo
  vos cuando compruebes que todo anda.

Lo recomendable igual es loguearte de nuevo con los dos perfiles (así el de escritura deja de
tener el permiso `youtube` completo) y después revocar el acceso viejo en
<https://myaccount.google.com/permissions>.

## 8. Comprobar contra tu cuenta

```bash
uv run python scripts/live_smoke.py
```

Hace `channels.list(mine=true)` con cada token (1 unidad por token) y verifica que el canal
coincida con `config.toml`.

## Problemas comunes

- **`invalid_grant`**: el refresh token venció o se revocó (app en Testing, cambio de
  contraseña, acceso revocado o más de 6 meses sin usarlo). Volvé a loguearte con
  `uv run youtube-studio-auth <perfil>`.
- **"Faltan permisos"** en `youtube_auth_status`: en la pantalla de consentimiento destildaste
  algún permiso; repetí el login y aceptá todos.
