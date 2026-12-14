# Seguridad

Este servidor puede leer analytics y, con el perfil de escritura, cambiar metadatos, subir
miniaturas y publicar comentarios en tu canal.

## Cómo se protegen las credenciales

- `secrets/` y `config.toml` están en `.gitignore`. Nunca los commitees.
- Los tokens se escriben con permisos `600` y nunca se imprimen ni se loguean.
- Hay dos tokens: `lectura` (el que se usa por defecto) y `escritura` (solo para herramientas que
  escriben). Ninguno pide el permiso `youtube` completo.
- Antes de escribir se comprueba que el token sea del canal configurado.
- Si perdés una máquina, revocá el acceso desde https://myaccount.google.com/permissions.

## Reportar problemas

Abrí un aviso de seguridad privado en GitHub. No publiques credenciales ni exploits en un issue.
