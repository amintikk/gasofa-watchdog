# Gasofa Watchdog

Bot de Telegram en Docker para vigilar cambios de precio en tus gasolineras favoritas de Espana usando la API oficial de precios de carburantes.

## Que hace

- Permite anadir gasolineras favoritas directamente desde Telegram
- Vigila cambios de precio para Gasoleo A, Gasoleo Premium, Gasolina 95 y Gasolina 98
- Avisa solo cuando hay un cambio real de precio
- Guarda favoritos y ajustes localmente
- Usa la API oficial del Ministerio para evitar scraping fragil

## Como funciona

1. Abres el bot en Telegram
2. Pulsas `Anadir gasolinera`
3. Eliges el combustible
4. Buscas por provincia o municipio, por ejemplo:
   - `Madrid Plenergy Ajalvir`
   - `Barcelona Shell diagonal`
   - `Valencia Repsol aeropuerto`
5. Seleccionas la estacion y queda en vigilancia

## Configuracion

Toda la configuracion se hace desde el propio bot:

- lista de gasolineras vigiladas
- frecuencia de comprobacion
- activar o desactivar alertas
- aviso al arrancar

## Arranque rapido

1. Copia `.env.example` a `.env`
2. Pon el token del bot en `TELEGRAM_BOT_TOKEN`
3. Opcionalmente fija `TELEGRAM_CHAT_ID`
4. Levanta el contenedor

```bash
docker compose up -d --build
```

Despues abre el bot en Telegram y envia `/start`.

## Variables de entorno

- `TELEGRAM_BOT_TOKEN`: token del bot
- `TELEGRAM_CHAT_ID`: chat autorizado; si lo dejas vacio, el primer chat privado que escriba al bot queda autorizado
- `POLL_INTERVAL_MINUTES`: intervalo de comprobacion por defecto
- `TELEGRAM_POLL_TIMEOUT_SECONDS`: timeout del long polling a Telegram
- `ALERTS_ENABLED`: activa o desactiva alertas al arrancar
- `STARTUP_NOTIFICATION`: envia o no un mensaje al iniciar el contenedor

## Fuente de datos

Precios obtenidos de la API oficial de carburantes de Espana:

`https://sedeaplicaciones.minetur.gob.es/ServiciosRESTCarburantes/PreciosCarburantes/`
