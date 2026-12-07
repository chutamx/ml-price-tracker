# Seguridad

## Reportar una vulnerabilidad

Usa **Security → Report a vulnerability** en este repositorio (aviso privado de GitHub). Por favor
no abras un issue público con detalles explotables.

## Manejo de credenciales

- El repositorio **no contiene secretos**. Los tokens de Cloudflare y Mercado Libre viven como
  *secrets* de GitHub Actions y se copian al Worker en el deploy; el ID de la base D1 se inyecta en
  el CI (`wrangler.jsonc` solo tiene un placeholder).
- Los tokens OAuth de Mercado Libre se guardan en D1 (cifrada en reposo por Cloudflare) y se borran
  con **Desconectar**.
- El deploy solo corre en la rama por defecto o manualmente; los pull requests, incluidos los de
  forks, ejecutan lint y tests sin acceso a secrets.
- Para desarrollo local usa `.dev.vars` (ignorado por git) a partir de `.dev.vars.example`.
- La API no tiene usuarios propios: en un despliegue público, protégela con Cloudflare Access
  (ver [docs/DEPLOY.md](docs/DEPLOY.md#6-login-con-cloudflare-access-recomendado)).
