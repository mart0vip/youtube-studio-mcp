# Clientes MCP

El servidor habla MCP por **stdio**. Se arranca con:

```bash
uv run --directory /ruta/a/youtube-studio-mcp youtube-studio-mcp
```

Busca `config.toml` en la raíz del repo, o donde diga la variable `YOUTUBE_STUDIO_CONFIG`. Las
rutas relativas del config se resuelven contra la carpeta del config, así que el directorio
desde el que lo lanza el cliente no importa.

En los ejemplos, reemplazá `/ruta/a/youtube-studio-mcp` por la carpeta del repo (por ejemplo
`/Users/<vos>/youtube-studio-mcp`). Si el cliente no hereda tu `PATH` (Claude Desktop, Pi),
usá la ruta absoluta de `uv` (`which uv`; con Homebrew suele ser `/opt/homebrew/bin/uv`).

## Claude Code

```bash
claude mcp add youtube-studio --scope user -- \
  uv run --directory /ruta/a/youtube-studio-mcp youtube-studio-mcp
```

Dentro del repo también sirve el `.mcp.json` versionado (alcance de proyecto). Comprobá con
`claude mcp list` o `/mcp` que aparezcan `youtube_auth_status` y `youtube_quota_status`.

## Claude Desktop

`~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "youtube-studio": {
      "command": "/opt/homebrew/bin/uv",
      "args": ["run", "--directory", "/ruta/a/youtube-studio-mcp", "youtube-studio-mcp"]
    }
  }
}
```

Reiniciá Claude Desktop después de editarlo.

## Pi (coding agent)

Pi lee los servidores de `~/.pi/agent/mcp.json`, en una entrada de `mcpServers` con
`command`, `args`, `cwd` y `env`:

```json
{
  "mcpServers": {
    "youtube-studio": {
      "command": "/opt/homebrew/bin/uv",
      "args": ["run", "youtube-studio-mcp"],
      "cwd": "/ruta/a/youtube-studio-mcp",
      "env": {
        "YOUTUBE_STUDIO_CONFIG": "/ruta/a/youtube-studio-mcp/config.toml"
      }
    }
  }
}
```

Si ya tenías la entrada del servidor original (`python3 ./scripts/server.py` con
`YOUTUBE_CLIENT_SECRETS` y `YOUTUBE_TOKEN_FILE`), reemplazala por esta: esas variables ya no se
usan; las rutas salen de `config.toml`.

## Otros clientes

Cualquier cliente MCP con soporte stdio sirve: comando `uv`, argumentos
`["run", "--directory", "/ruta/a/youtube-studio-mcp", "youtube-studio-mcp"]`.
