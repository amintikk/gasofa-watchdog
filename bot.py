import html
import json
import os
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict
from dataclasses import dataclass
from decimal import Decimal
from decimal import InvalidOperation
from typing import Any
from typing import Optional


API_BASE = "https://sedeaplicaciones.minetur.gob.es/ServiciosRESTCarburantes/PreciosCarburantes"


COMMON_PRODUCTS = {
    1: {"key": "gas95", "label": "Gasolina 95", "short": "G95"},
    3: {"key": "gas98", "label": "Gasolina 98", "short": "G98"},
    4: {"key": "diesel", "label": "Gasoleo A", "short": "Diesel"},
    5: {"key": "dieselplus", "label": "Gasoleo Premium", "short": "Diesel+"},
}


PROVINCE_ALIASES = {
    "alava": "01",
    "araba": "01",
    "araba alava": "01",
    "alacant": "03",
    "alicante": "03",
    "illes balears": "07",
    "balears": "07",
    "illes": "07",
    "castellon": "12",
    "castello": "12",
    "a coruna": "15",
    "la coruna": "15",
    "coruna": "15",
    "girona": "17",
    "gerona": "17",
    "guipuzcoa": "20",
    "gipuzkoa": "20",
    "huelva": "21",
    "jaen": "23",
    "lleida": "25",
    "lerida": "25",
    "ourense": "32",
    "orense": "32",
    "palmas": "35",
    "las palmas": "35",
    "pontevedra": "36",
    "la rioja": "26",
    "rioja": "26",
    "santa cruz de tenerife": "38",
    "tenerife": "38",
    "sevilla": "41",
    "bizkaia": "48",
    "vizcaya": "48",
    "valencia": "46",
    "valencia valencia": "46",
}


def env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return int(raw)


def env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "si"}


def utc_timestamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())


def log(message: str) -> None:
    print(f"[{utc_timestamp()}] {message}", flush=True)


def escape(value: Any) -> str:
    return html.escape(str(value))


def normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii")
    cleaned = "".join(ch if ch.isalnum() else " " for ch in ascii_only.lower())
    return " ".join(cleaned.split())


def format_pre_block(rows: list[tuple[str, str]]) -> str:
    width = max(len(label) for label, _ in rows)
    body = "\n".join(f"{label.ljust(width)}  {value}" for label, value in rows)
    return f"<pre>{escape(body)}</pre>"


def parse_price(raw_value: str) -> Optional[Decimal]:
    if not raw_value:
        return None
    try:
        return Decimal(raw_value.replace(",", "."))
    except (InvalidOperation, AttributeError):
        return None


def format_price(price: Optional[Decimal]) -> str:
    if price is None:
        return "s/d"
    return f"{price:.3f} EUR/L"


def format_delta(old_price: Decimal, new_price: Decimal) -> str:
    delta = new_price - old_price
    sign = "+" if delta >= 0 else ""
    return f"{sign}{delta:.3f} EUR/L"


def google_maps_url(latitude: str, longitude: str) -> Optional[str]:
    if not latitude or not longitude:
        return None
    lat = latitude.replace(",", ".").strip()
    lon = longitude.replace(",", ".").strip()
    if not lat or not lon:
        return None
    return f"https://www.google.com/maps?q={lat},{lon}"


@dataclass
class Settings:
    poll_interval_minutes: int
    alerts_enabled: bool
    startup_notification: bool


@dataclass
class WatchItem:
    station_id: str
    province_id: str
    product_id: int
    product_label: str
    station_label: str
    brand: str
    municipality: str
    address: str
    schedule: str
    latitude: str
    longitude: str
    last_price: str = ""
    last_checked_at: str = ""
    last_change_at: str = ""
    missing_count: int = 0


@dataclass
class PendingAction:
    kind: str
    product_id: int


class FuelApiClient:
    def request_json(self, path: str) -> Any:
        request = urllib.request.Request(
            url=f"{API_BASE}{path}",
            headers={
                "User-Agent": "gas-price-watchdog/1.0",
                "Connection": "close",
            },
            method="GET",
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))

    def fetch_provinces(self) -> list[dict[str, str]]:
        return self.request_json("/Listados/Provincias/")

    def fetch_municipalities(self) -> list[dict[str, str]]:
        return self.request_json("/Listados/Municipios/")

    def fetch_stations(self, province_id: str, product_id: int) -> dict[str, Any]:
        return self.request_json(f"/EstacionesTerrestres/FiltroProvinciaProducto/{province_id}/{product_id}")


class GasPriceWatchdogBot:
    def __init__(self) -> None:
        self.token = os.environ["TELEGRAM_BOT_TOKEN"]
        self.configured_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.state_file = os.getenv("STATE_FILE", "/data/state.json")
        self.telegram_poll_timeout = env_int("TELEGRAM_POLL_TIMEOUT_SECONDS", 25)

        self.default_settings = Settings(
            poll_interval_minutes=env_int("POLL_INTERVAL_MINUTES", 30),
            alerts_enabled=env_bool("ALERTS_ENABLED", True),
            startup_notification=env_bool("STARTUP_NOTIFICATION", False),
        )

        self.lock = threading.Lock()
        self.api = FuelApiClient()
        self.provinces, self.municipalities = self.load_reference_data()
        self.province_names = {item["IDPovincia"]: item["Provincia"] for item in self.provinces}
        self.province_aliases = self.build_province_aliases(self.provinces)
        self.municipality_aliases = self.build_municipality_aliases(self.municipalities)

        self.settings = self.default_settings
        self.watches: list[WatchItem] = []
        self.pending_action: Optional[PendingAction] = None
        self.authorized_chat_id: str = self.configured_chat_id
        self.update_offset = 0
        self.bot_username = ""
        self.load_state()

        if self.configured_chat_id:
            self.authorized_chat_id = self.configured_chat_id

    def load_reference_data(self) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
        while True:
            try:
                return self.api.fetch_provinces(), self.api.fetch_municipalities()
            except Exception as exc:  # noqa: BLE001
                log(f"Fuel API unavailable during startup: {exc}; retrying in 60s")
                time.sleep(60)

    def build_province_aliases(self, provinces: list[dict[str, str]]) -> dict[str, str]:
        aliases = dict(PROVINCE_ALIASES)
        for item in provinces:
            province_id = item["IDPovincia"]
            aliases[normalize_text(item["Provincia"])] = province_id
            aliases[normalize_text(item["CCAA"] + " " + item["Provincia"])] = province_id
        return aliases

    def build_municipality_aliases(self, municipalities: list[dict[str, str]]) -> dict[str, set[str]]:
        aliases: dict[str, set[str]] = {}
        for item in municipalities:
            province_id = str(item["IDProvincia"])
            normalized = normalize_text(item["Municipio"])
            if not normalized:
                continue

            candidates = {normalized}
            tokens = normalized.split()
            for size in range(2, min(4, len(tokens)) + 1):
                candidates.add(" ".join(tokens[-size:]))

            for alias in candidates:
                aliases.setdefault(alias, set()).add(province_id)
        return aliases

    def api_request(self, method: str, params: Optional[dict[str, Any]] = None, timeout: int = 15) -> Any:
        encoded: dict[str, str] = {}
        for key, value in (params or {}).items():
            if isinstance(value, bool):
                encoded[key] = "true" if value else "false"
            elif isinstance(value, (list, dict)):
                encoded[key] = json.dumps(value)
            else:
                encoded[key] = str(value)

        payload = urllib.parse.urlencode(encoded).encode("utf-8")
        request = urllib.request.Request(
            url=f"https://api.telegram.org/bot{self.token}/{method}",
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
            if not body.get("ok", False):
                raise RuntimeError(f"Telegram API rejected {method}: {body}")
            return body["result"]

    def send_message(
        self,
        text: str,
        chat_id: Optional[str] = None,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> None:
        target_chat = chat_id or self.authorized_chat_id
        if not target_chat:
            return

        params: dict[str, Any] = {
            "chat_id": target_chat,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            params["reply_markup"] = reply_markup
        self.api_request("sendMessage", params)

    def edit_message(
        self,
        chat_id: str,
        message_id: int,
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> None:
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            params["reply_markup"] = reply_markup
        try:
            self.api_request("editMessageText", params)
        except RuntimeError as exc:
            if "message is not modified" in str(exc).lower():
                return
            raise

    def answer_callback_query(self, callback_query_id: str, text: Optional[str] = None) -> None:
        params = {"callback_query_id": callback_query_id}
        if text:
            params["text"] = text
        self.api_request("answerCallbackQuery", params)

    def set_bot_commands(self) -> None:
        self.api_request(
            "setMyCommands",
            {
                "commands": [
                    {"command": "start", "description": "Abrir menu principal"},
                    {"command": "anadir", "description": "Anadir gasolinera a vigilancia"},
                    {"command": "lista", "description": "Ver gasolineras vigiladas"},
                    {"command": "ajustes", "description": "Cambiar ajustes del bot"},
                    {"command": "ayuda", "description": "Mostrar ayuda rapida"},
                    {"command": "cancelar", "description": "Cancelar paso actual"},
                ]
            },
        )

    def set_bot_profile(self) -> None:
        self.api_request(
            "setMyDescription",
            {
                "description": (
                    "Vigila cambios de precio en tus gasolineras favoritas de Espana y recibe avisos en Telegram "
                    "cuando cambie la gasolina o el gasoleo."
                )
            },
        )
        self.api_request(
            "setMyShortDescription",
            {"short_description": "Alertas en Telegram para cambios de precio en tus gasolineras favoritas."},
        )

    def load_state(self) -> None:
        try:
            with open(self.state_file, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            self.settings = self.default_settings
            return
        except Exception as exc:  # noqa: BLE001
            log(f"Could not load state file: {exc}")
            self.settings = self.default_settings
            return

        raw_settings = payload.get("settings", {})
        self.settings = Settings(
            poll_interval_minutes=int(raw_settings.get("poll_interval_minutes", self.default_settings.poll_interval_minutes)),
            alerts_enabled=bool(raw_settings.get("alerts_enabled", self.default_settings.alerts_enabled)),
            startup_notification=bool(raw_settings.get("startup_notification", self.default_settings.startup_notification)),
        )
        self.authorized_chat_id = str(payload.get("authorized_chat_id", self.authorized_chat_id or "")).strip()
        self.update_offset = int(payload.get("update_offset", 0))

        raw_pending = payload.get("pending_action")
        if isinstance(raw_pending, dict) and raw_pending.get("kind") and raw_pending.get("product_id"):
            self.pending_action = PendingAction(
                kind=str(raw_pending["kind"]),
                product_id=int(raw_pending["product_id"]),
            )

        self.watches = []
        for item in payload.get("watches", []):
            self.watches.append(
                WatchItem(
                    station_id=str(item["station_id"]),
                    province_id=str(item["province_id"]),
                    product_id=int(item["product_id"]),
                    product_label=str(item["product_label"]),
                    station_label=str(item["station_label"]),
                    brand=str(item.get("brand", "")),
                    municipality=str(item.get("municipality", "")),
                    address=str(item.get("address", "")),
                    schedule=str(item.get("schedule", "")),
                    latitude=str(item.get("latitude", "")),
                    longitude=str(item.get("longitude", "")),
                    last_price=str(item.get("last_price", "")),
                    last_checked_at=str(item.get("last_checked_at", "")),
                    last_change_at=str(item.get("last_change_at", "")),
                    missing_count=int(item.get("missing_count", 0)),
                )
            )

    def save_state_locked(self) -> None:
        directory = os.path.dirname(self.state_file)
        if directory:
            os.makedirs(directory, exist_ok=True)

        payload = {
            "authorized_chat_id": self.authorized_chat_id,
            "settings": asdict(self.settings),
            "pending_action": asdict(self.pending_action) if self.pending_action else None,
            "update_offset": self.update_offset,
            "watches": [asdict(item) for item in self.watches],
        }
        temp_file = f"{self.state_file}.tmp"
        with open(temp_file, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
        os.replace(temp_file, self.state_file)

    def main_menu(self) -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "Anadir gasolinera", "callback_data": "menu:add"},
                    {"text": "Mis vigiladas", "callback_data": "menu:list"},
                ],
                [
                    {"text": "Ajustes", "callback_data": "menu:settings"},
                    {"text": "Ayuda", "callback_data": "menu:help"},
                ],
            ]
        }

    def product_keyboard(self) -> dict[str, Any]:
        rows = []
        for product_id, product in COMMON_PRODUCTS.items():
            rows.append([{"text": product["label"], "callback_data": f"pickproduct:{product_id}"}])
        rows.append([{"text": "Cancelar", "callback_data": "menu:cancel"}])
        return {"inline_keyboard": rows}

    def settings_keyboard(self) -> dict[str, Any]:
        alerts_label = "Desactivar alertas" if self.settings.alerts_enabled else "Activar alertas"
        startup_label = (
            "Desactivar aviso al arrancar"
            if self.settings.startup_notification
            else "Activar aviso al arrancar"
        )
        return {
            "inline_keyboard": [
                [
                    {"text": "5 min", "callback_data": "setinterval:5"},
                    {"text": "10 min", "callback_data": "setinterval:10"},
                    {"text": "15 min", "callback_data": "setinterval:15"},
                ],
                [
                    {"text": "30 min", "callback_data": "setinterval:30"},
                    {"text": "60 min", "callback_data": "setinterval:60"},
                ],
                [
                    {"text": alerts_label, "callback_data": "toggle:alerts"},
                ],
                [
                    {"text": startup_label, "callback_data": "toggle:startup"},
                ],
                [
                    {"text": "Volver al menu", "callback_data": "menu:start"},
                ],
            ]
        }

    def format_welcome_message(self) -> str:
        return "\n".join(
            [
                "<b>Gasofa Watchdog</b>",
                "Vigila tus gasolineras favoritas de Espana y recibe un aviso cuando cambie el precio del gasoleo o la gasolina.",
                format_pre_block(
                    [
                        ("/anadir", "Elegir combustible y buscar estacion"),
                        ("/lista", "Ver gasolineras vigiladas"),
                        ("/ajustes", "Frecuencia y alertas"),
                        ("/ayuda", "Ayuda rapida"),
                    ]
                ),
                "Consejo: pulsa <code>Anadir gasolinera</code>, elige un combustible y despues envia algo como <code>Madrid Plenergy Ajalvir</code>.",
            ]
        )

    def format_help_message(self) -> str:
        return "\n".join(
            [
                "<b>Como funciona</b>",
                format_pre_block(
                    [
                        ("1", "Pulsa Anadir gasolinera"),
                        ("2", "Elige un combustible"),
                        ("3", "Envia provincia o municipio + busqueda"),
                        ("4", "Pulsa Anadir en la gasolinera correcta"),
                    ]
                ),
                "<b>Ejemplos</b>",
                format_pre_block(
                    [
                        ("Buscar", "Madrid Plenergy Ajalvir"),
                        ("Buscar", "Valencia Repsol aeropuerto"),
                        ("Buscar", "Barcelona Shell diagonal"),
                        ("Cancelar", "/cancelar"),
                    ]
                ),
                "El bot usa la API oficial espanola de precios de carburantes y solo avisa cuando cambia el precio de una estacion vigilada.",
            ]
        )

    def format_settings_message(self) -> str:
        return "\n".join(
            [
                "<b>Ajustes del vigilante</b>",
                format_pre_block(
                    [
                        ("Intervalo", f"{self.settings.poll_interval_minutes} min"),
                        ("Alertas", "ON" if self.settings.alerts_enabled else "OFF"),
                        ("Arranque", "ON" if self.settings.startup_notification else "OFF"),
                        ("Vigiladas", str(len(self.watches))),
                    ]
                ),
                "Usa los botones de abajo para cambiar la configuracion al instante.",
            ]
        )

    def format_watch_list(self) -> str:
        if not self.watches:
            return "\n".join(
                [
                    "<b>Aun no vigilas ninguna gasolinera</b>",
                    "Usa <code>/anadir</code> o el menu principal para anadir la primera.",
                ]
            )

        parts = ["<b>Tus gasolineras vigiladas</b>"]
        for index, watch in enumerate(self.watches, start=1):
            parts.append(
                format_pre_block(
                    [
                        ("#", str(index)),
                        ("Comb.", watch.product_label),
                        ("Estacion", watch.station_label),
                        ("Precio", format_price(parse_price(watch.last_price))),
                        ("Actualiz.", watch.last_checked_at or "s/d"),
                    ]
                )
            )
        parts.append("Usa los botones de abajo para eliminar una vigilancia.")
        return "\n".join(parts)

    def watch_list_keyboard(self) -> Optional[dict[str, Any]]:
        if not self.watches:
            return None

        rows: list[list[dict[str, str]]] = []
        for index, watch in enumerate(self.watches, start=1):
            rows.append(
                [
                    {
                        "text": f"Eliminar #{index}",
                        "callback_data": f"remove:{watch.station_id}:{watch.product_id}",
                    }
                ]
            )
        rows.append([{"text": "Volver al menu", "callback_data": "menu:start"}])
        return {"inline_keyboard": rows}

    def format_search_prompt(self, product_id: int) -> str:
        product = COMMON_PRODUCTS[product_id]
        return "\n".join(
            [
                f"<b>Anadir vigilancia para {escape(product['label'])}</b>",
                "Envia una provincia o municipio seguido de una busqueda de estacion.",
                format_pre_block(
                    [
                        ("Ejemplo", "Madrid Plenergy Ajalvir"),
                        ("Ejemplo", "Barcelona Shell diagonal"),
                        ("Ejemplo", "Valencia Repsol aeropuerto"),
                        ("Consejo", "Envia solo la provincia para ver opciones baratas"),
                    ]
                ),
                "Usa <code>/cancelar</code> para detener este paso.",
            ]
        )

    def format_search_results(
        self,
        province_id: str,
        product_id: int,
        query: str,
        results: list[dict[str, Any]],
        updated_at: str,
    ) -> str:
        province_name = self.province_names.get(province_id, province_id)
        product = COMMON_PRODUCTS[product_id]
        lines = [f"<b>{escape(product['label'])} en {escape(province_name)}</b>"]
        if query:
            lines.append(f"Busqueda: <code>{escape(query)}</code>")

        rows: list[tuple[str, str]] = []
        for index, item in enumerate(results, start=1):
            price = format_price(parse_price(item.get("PrecioProducto", "")))
            label = f"{item.get('Rótulo', 'Sin rotulo')} | {item.get('Municipio', '')}"
            details = f"{price} | {item.get('Dirección', '')}"
            rows.append((str(index), f"{label} | {details}"))

        lines.append(format_pre_block(rows))
        lines.append(f"Actualizacion oficial: <code>{escape(updated_at)}</code>")
        lines.append("Pulsa un boton para empezar a vigilar una de estas gasolineras.")
        return "\n".join(lines)

    def search_results_keyboard(
        self,
        province_id: str,
        product_id: int,
        results: list[dict[str, Any]],
    ) -> dict[str, Any]:
        rows: list[list[dict[str, str]]] = []
        for index, item in enumerate(results, start=1):
            rows.append(
                [
                    {
                        "text": f"Anadir #{index}",
                        "callback_data": f"watch:{province_id}:{product_id}:{item['IDEESS']}",
                    }
                ]
            )
        rows.append([{"text": "Buscar otra vez", "callback_data": f"pickproduct:{product_id}"}])
        rows.append([{"text": "Volver al menu", "callback_data": "menu:start"}])
        return {"inline_keyboard": rows}

    def parse_province_and_query(self, user_text: str) -> tuple[Optional[str], str]:
        normalized = normalize_text(user_text)
        if not normalized:
            return None, ""

        tokens = normalized.split()
        for size in range(min(5, len(tokens)), 0, -1):
            prefix = " ".join(tokens[:size])
            province_id = self.province_aliases.get(prefix)
            if province_id:
                remainder = " ".join(tokens[size:])
                return province_id, remainder

        for size in range(min(6, len(tokens)), 0, -1):
            prefix = " ".join(tokens[:size])
            province_ids = self.municipality_aliases.get(prefix)
            if province_ids and len(province_ids) == 1:
                return next(iter(province_ids)), normalized
        return None, normalized

    def station_search_score(self, station: dict[str, Any], query: str) -> tuple[int, Decimal]:
        price = parse_price(station.get("PrecioProducto", "")) or Decimal("999")
        if not query:
            return (0, price)

        haystack = normalize_text(
            " ".join(
                [
                    station.get("Rótulo", ""),
                    station.get("Municipio", ""),
                    station.get("Localidad", ""),
                    station.get("Dirección", ""),
                ]
            )
        )
        score = 0
        for token in query.split():
            if token in haystack:
                score += 10
        if query in haystack:
            score += 30
        brand = normalize_text(station.get("Rótulo", ""))
        municipality = normalize_text(station.get("Municipio", ""))
        if query and query in brand:
            score += 20
        if query and query in municipality:
            score += 15
        return (-score, price)

    def search_stations(self, province_id: str, product_id: int, query: str) -> tuple[str, list[dict[str, Any]]]:
        payload = self.api.fetch_stations(province_id, product_id)
        stations = payload.get("ListaEESSPrecio", [])
        updated_at = str(payload.get("Fecha", "n/a"))
        sorted_stations = sorted(stations, key=lambda item: self.station_search_score(item, query))
        if query:
            filtered = [item for item in sorted_stations if self.station_search_score(item, query)[0] < 0]
            if filtered:
                sorted_stations = filtered
        return updated_at, sorted_stations[:8]

    def find_station(self, province_id: str, product_id: int, station_id: str) -> tuple[str, Optional[dict[str, Any]]]:
        payload = self.api.fetch_stations(province_id, product_id)
        updated_at = str(payload.get("Fecha", "n/a"))
        for item in payload.get("ListaEESSPrecio", []):
            if str(item.get("IDEESS")) == station_id:
                return updated_at, item
        return updated_at, None

    def ensure_authorized_chat(self, message: dict[str, Any]) -> bool:
        chat_id = str(message.get("chat", {}).get("id", ""))
        chat_type = str(message.get("chat", {}).get("type", ""))
        if not chat_id:
            return False

        with self.lock:
            if self.authorized_chat_id:
                return chat_id == self.authorized_chat_id
            if chat_type != "private":
                return False
            self.authorized_chat_id = chat_id
            self.save_state_locked()
            log(f"Authorized first private chat: {chat_id}")
            return True

    def handle_add_command(self) -> tuple[str, dict[str, Any]]:
        return (
            "<b>Elige un combustible para vigilar</b>\nPulsa uno de los botones de abajo.",
            self.product_keyboard(),
        )

    def view_for_menu_action(self, action: str) -> tuple[str, Optional[dict[str, Any]]]:
        if action == "start":
            return self.format_welcome_message(), self.main_menu()
        if action == "add":
            return self.handle_add_command()
        if action == "list":
            return self.format_watch_list(), self.watch_list_keyboard() or self.main_menu()
        if action == "settings":
            return self.format_settings_message(), self.settings_keyboard()
        if action == "help":
            return self.format_help_message(), self.main_menu()
        if action == "cancel":
            with self.lock:
                self.pending_action = None
                self.save_state_locked()
            return "Paso actual cancelado.", self.main_menu()
        return self.format_welcome_message(), self.main_menu()

    def handle_search_message(self, text: str, chat_id: str) -> None:
        with self.lock:
            pending = self.pending_action

        if not pending or pending.kind != "search_station":
            self.send_message("Usa <code>/anadir</code> primero y luego envia tu busqueda.", chat_id=chat_id)
            return

        province_id, query = self.parse_province_and_query(text)
        if not province_id:
            self.send_message(
                "No he podido identificar la provincia o municipio. Envia algo como <code>Madrid Plenergy Ajalvir</code> o <code>Barcelona Shell diagonal</code>.",
                chat_id=chat_id,
            )
            return

        try:
            updated_at, results = self.search_stations(province_id, pending.product_id, query)
        except Exception as exc:  # noqa: BLE001
            log(f"Station search failed: {exc}")
            self.send_message("La API oficial de carburantes no ha respondido bien. Prueba otra vez en un momento.", chat_id=chat_id)
            return

        if not results:
            self.send_message(
                "No hay resultados para esa busqueda. Prueba algo mas corto o envia solo la provincia.",
                chat_id=chat_id,
            )
            return

        with self.lock:
            self.pending_action = None
            self.save_state_locked()

        self.send_message(
            self.format_search_results(province_id, pending.product_id, query, results, updated_at),
            chat_id=chat_id,
            reply_markup=self.search_results_keyboard(province_id, pending.product_id, results),
        )

    def add_watch(self, province_id: str, product_id: int, station: dict[str, Any], updated_at: str) -> tuple[bool, WatchItem]:
        station_id = str(station["IDEESS"])
        product_label = COMMON_PRODUCTS[product_id]["label"]
        station_label = f"{station.get('Rótulo', 'Sin rotulo')} - {station.get('Municipio', '')}"
        new_watch = WatchItem(
            station_id=station_id,
            province_id=province_id,
            product_id=product_id,
            product_label=product_label,
            station_label=station_label,
            brand=str(station.get("Rótulo", "")),
            municipality=str(station.get("Municipio", "")),
            address=str(station.get("Dirección", "")),
            schedule=str(station.get("Horario", "")),
            latitude=str(station.get("Latitud", "")),
            longitude=str(station.get("Longitud (WGS84)", "")),
            last_price=str(station.get("PrecioProducto", "")),
            last_checked_at=updated_at,
            last_change_at=updated_at,
            missing_count=0,
        )

        with self.lock:
            for index, watch in enumerate(self.watches):
                if watch.station_id == station_id and watch.product_id == product_id:
                    self.watches[index] = new_watch
                    self.save_state_locked()
                    return False, new_watch

            self.watches.append(new_watch)
            self.save_state_locked()
            return True, new_watch

    def remove_watch(self, station_id: str, product_id: int) -> bool:
        with self.lock:
            original_len = len(self.watches)
            self.watches = [
                watch for watch in self.watches if not (watch.station_id == station_id and watch.product_id == product_id)
            ]
            changed = len(self.watches) != original_len
            if changed:
                self.save_state_locked()
            return changed

    def format_watch_added_message(self, watch: WatchItem, created: bool) -> str:
        header = "Vigilancia creada" if created else "Vigilancia actualizada"
        return "\n".join(
            [
                f"<b>{header}</b>",
                format_pre_block(
                    [
                        ("Comb.", watch.product_label),
                        ("Estacion", watch.station_label),
                        ("Direccion", watch.address),
                        ("Precio", format_price(parse_price(watch.last_price))),
                        ("Horario", watch.schedule or "s/d"),
                    ]
                ),
                "Recibiras un aviso en Telegram cada vez que cambie este precio.",
            ]
        )

    def watch_actions_keyboard(self, watch: WatchItem) -> Optional[dict[str, Any]]:
        maps_url = google_maps_url(watch.latitude, watch.longitude)
        rows: list[list[dict[str, str]]] = []
        if maps_url:
            rows.append([{"text": "Abrir mapa", "url": maps_url}])
        rows.append([{"text": "Mis vigiladas", "callback_data": "menu:list"}])
        return {"inline_keyboard": rows}

    def format_price_change_message(
        self,
        watch: WatchItem,
        old_price: Decimal,
        new_price: Decimal,
        updated_at: str,
    ) -> str:
        return "\n".join(
            [
                "<b>El precio ha cambiado</b>",
                format_pre_block(
                    [
                        ("Comb.", watch.product_label),
                        ("Estacion", watch.station_label),
                        ("Antes", format_price(old_price)),
                        ("Ahora", format_price(new_price)),
                        ("Cambio", format_delta(old_price, new_price)),
                        ("Actualiz.", updated_at),
                    ]
                ),
                f"<code>{escape(watch.address)}</code>",
            ]
        )

    def handle_command(self, command: str, chat_id: str) -> None:
        if command in {"start", "inicio"}:
            self.send_message(self.format_welcome_message(), chat_id=chat_id, reply_markup=self.main_menu())
        elif command in {"help", "ayuda"}:
            self.send_message(self.format_help_message(), chat_id=chat_id, reply_markup=self.main_menu())
        elif command in {"add", "anadir", "añadir"}:
            text, keyboard = self.handle_add_command()
            self.send_message(text, chat_id=chat_id, reply_markup=keyboard)
        elif command in {"list", "lista"}:
            self.send_message(self.format_watch_list(), chat_id=chat_id, reply_markup=self.watch_list_keyboard())
        elif command in {"settings", "ajustes"}:
            self.send_message(self.format_settings_message(), chat_id=chat_id, reply_markup=self.settings_keyboard())
        elif command in {"cancel", "cancelar"}:
            with self.lock:
                self.pending_action = None
                self.save_state_locked()
            self.send_message("Paso actual cancelado.", chat_id=chat_id, reply_markup=self.main_menu())
        else:
            self.send_message(self.format_help_message(), chat_id=chat_id, reply_markup=self.main_menu())

    def handle_message(self, message: dict[str, Any]) -> None:
        if not self.ensure_authorized_chat(message):
            return

        chat_id = str(message.get("chat", {}).get("id", ""))
        text = str(message.get("text", "")).strip()
        if not text:
            return

        if text.startswith("/"):
            command = text[1:].split("@", maxsplit=1)[0].split()[0].lower()
            log(f"Command received: /{command}")
            self.handle_command(command, chat_id)
            return

        self.handle_search_message(text, chat_id)

    def handle_menu_action(self, action: str, chat_id: str) -> None:
        text, keyboard = self.view_for_menu_action(action)
        self.send_message(text, chat_id=chat_id, reply_markup=keyboard)

    def show_panel(
        self,
        chat_id: str,
        message_id: Optional[int],
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> None:
        if message_id is None:
            self.send_message(text, chat_id=chat_id, reply_markup=reply_markup)
            return
        self.edit_message(chat_id, message_id, text, reply_markup=reply_markup)

    def handle_callback_query(self, callback_query: dict[str, Any]) -> None:
        callback_id = str(callback_query.get("id", ""))
        message = callback_query.get("message", {})
        chat_id = str(message.get("chat", {}).get("id", ""))
        message_id = int(message.get("message_id", 0)) if message.get("message_id") else None
        data = str(callback_query.get("data", ""))

        if not self.authorized_chat_id or chat_id != self.authorized_chat_id:
            self.answer_callback_query(callback_id, "Chat no autorizado")
            return

        try:
            if data.startswith("menu:"):
                action = data.split(":", maxsplit=1)[1]
                text, keyboard = self.view_for_menu_action(action)
                self.show_panel(chat_id, message_id, text, reply_markup=keyboard)
                self.answer_callback_query(callback_id)
                return

            if data.startswith("pickproduct:"):
                product_id = int(data.split(":", maxsplit=1)[1])
                with self.lock:
                    self.pending_action = PendingAction(kind="search_station", product_id=product_id)
                    self.save_state_locked()
                self.show_panel(
                    chat_id,
                    message_id,
                    self.format_search_prompt(product_id),
                    reply_markup={"inline_keyboard": [[{"text": "Volver al menu", "callback_data": "menu:start"}]]},
                )
                self.answer_callback_query(callback_id, "Envia tu busqueda por el chat")
                return

            if data.startswith("watch:"):
                _, province_id, product_id_raw, station_id = data.split(":")
                product_id = int(product_id_raw)
                updated_at, station = self.find_station(province_id, product_id, station_id)
                if station is None:
                    self.answer_callback_query(callback_id, "Estacion no encontrada en la API oficial")
                    return
                created, watch = self.add_watch(province_id, product_id, station, updated_at)
                self.show_panel(
                    chat_id,
                    message_id,
                    self.format_watch_added_message(watch, created),
                    reply_markup=self.watch_actions_keyboard(watch),
                )
                self.answer_callback_query(callback_id, "Vigilancia guardada")
                return

            if data.startswith("remove:"):
                _, station_id, product_id_raw = data.split(":")
                removed = self.remove_watch(station_id, int(product_id_raw))
                text = "Vigilancia eliminada." if removed else "No se encontro esa vigilancia."
                if removed:
                    panel_text = self.format_watch_list()
                    panel_markup = self.watch_list_keyboard() or self.main_menu()
                    self.show_panel(chat_id, message_id, panel_text, reply_markup=panel_markup)
                else:
                    self.show_panel(chat_id, message_id, text, reply_markup=self.main_menu())
                self.answer_callback_query(callback_id, text)
                return

            if data.startswith("setinterval:"):
                minutes = int(data.split(":", maxsplit=1)[1])
                with self.lock:
                    self.settings = Settings(
                        poll_interval_minutes=minutes,
                        alerts_enabled=self.settings.alerts_enabled,
                        startup_notification=self.settings.startup_notification,
                    )
                    self.save_state_locked()
                self.show_panel(chat_id, message_id, self.format_settings_message(), reply_markup=self.settings_keyboard())
                self.answer_callback_query(callback_id, f"Intervalo fijado a {minutes} min")
                return

            if data == "toggle:alerts":
                with self.lock:
                    self.settings = Settings(
                        poll_interval_minutes=self.settings.poll_interval_minutes,
                        alerts_enabled=not self.settings.alerts_enabled,
                        startup_notification=self.settings.startup_notification,
                    )
                    self.save_state_locked()
                self.show_panel(chat_id, message_id, self.format_settings_message(), reply_markup=self.settings_keyboard())
                self.answer_callback_query(callback_id, "Alertas actualizadas")
                return

            if data == "toggle:startup":
                with self.lock:
                    self.settings = Settings(
                        poll_interval_minutes=self.settings.poll_interval_minutes,
                        alerts_enabled=self.settings.alerts_enabled,
                        startup_notification=not self.settings.startup_notification,
                    )
                    self.save_state_locked()
                self.show_panel(chat_id, message_id, self.format_settings_message(), reply_markup=self.settings_keyboard())
                self.answer_callback_query(callback_id, "Ajuste de arranque actualizado")
                return
        except Exception as exc:  # noqa: BLE001
            log(f"Callback handling failed: {exc}")
            self.answer_callback_query(callback_id, "La accion ha fallado")

    def telegram_loop(self) -> None:
        while True:
            try:
                updates = self.api_request(
                    "getUpdates",
                    {
                        "offset": self.update_offset,
                        "timeout": self.telegram_poll_timeout,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    timeout=self.telegram_poll_timeout + 10,
                )
                for update in updates:
                    update_id = int(update["update_id"])
                    if update.get("message"):
                        self.handle_message(update["message"])
                    elif update.get("callback_query"):
                        self.handle_callback_query(update["callback_query"])
                    with self.lock:
                        self.update_offset = update_id + 1
                        self.save_state_locked()
            except urllib.error.URLError as exc:
                log(f"Telegram network error: {exc}")
                time.sleep(5)
            except Exception as exc:  # noqa: BLE001
                log(f"Telegram loop error: {exc}")
                time.sleep(5)

    def check_prices_once(self) -> None:
        with self.lock:
            settings = self.settings
            watches_snapshot = list(self.watches)
            target_chat_id = self.authorized_chat_id

        if not settings.alerts_enabled or not watches_snapshot or not target_chat_id:
            return

        grouped: dict[tuple[str, int], list[WatchItem]] = {}
        for watch in watches_snapshot:
            grouped.setdefault((watch.province_id, watch.product_id), []).append(watch)

        for (province_id, product_id), watches in grouped.items():
            try:
                payload = self.api.fetch_stations(province_id, product_id)
            except Exception as exc:  # noqa: BLE001
                log(f"Fuel API error for province={province_id} product={product_id}: {exc}")
                continue

            updated_at = str(payload.get("Fecha", "n/a"))
            station_map = {
                str(item.get("IDEESS")): item for item in payload.get("ListaEESSPrecio", [])
            }

            for watch in watches:
                station = station_map.get(watch.station_id)
                if station is None:
                    with self.lock:
                        for index, current in enumerate(self.watches):
                            if current.station_id == watch.station_id and current.product_id == watch.product_id:
                                self.watches[index].missing_count += 1
                                self.watches[index].last_checked_at = updated_at
                                self.save_state_locked()
                                break
                    continue

                new_price = parse_price(str(station.get("PrecioProducto", "")))
                if new_price is None:
                    continue

                old_price = parse_price(watch.last_price)
                should_notify = old_price is not None and new_price != old_price

                refreshed = WatchItem(
                    station_id=watch.station_id,
                    province_id=watch.province_id,
                    product_id=watch.product_id,
                    product_label=watch.product_label,
                    station_label=f"{station.get('Rótulo', 'Sin rotulo')} - {station.get('Municipio', '')}",
                    brand=str(station.get("Rótulo", "")),
                    municipality=str(station.get("Municipio", "")),
                    address=str(station.get("Dirección", "")),
                    schedule=str(station.get("Horario", "")),
                    latitude=str(station.get("Latitud", "")),
                    longitude=str(station.get("Longitud (WGS84)", "")),
                    last_price=str(station.get("PrecioProducto", "")),
                    last_checked_at=updated_at,
                    last_change_at=updated_at if should_notify or not watch.last_change_at else watch.last_change_at,
                    missing_count=0,
                )

                with self.lock:
                    for index, current in enumerate(self.watches):
                        if current.station_id == watch.station_id and current.product_id == watch.product_id:
                            self.watches[index] = refreshed
                            self.save_state_locked()
                            break

                if should_notify and old_price is not None:
                    self.send_message(
                        self.format_price_change_message(refreshed, old_price, new_price, updated_at),
                        chat_id=target_chat_id,
                        reply_markup=self.watch_actions_keyboard(refreshed),
                    )
                    log(
                        f"Price changed for station={watch.station_id} product={watch.product_id} "
                        f"{old_price} -> {new_price}"
                    )

    def price_loop(self) -> None:
        while True:
            sleep_seconds = self.settings.poll_interval_minutes * 60
            try:
                self.check_prices_once()
                with self.lock:
                    sleep_seconds = self.settings.poll_interval_minutes * 60
            except Exception as exc:  # noqa: BLE001
                log(f"Price loop error: {exc}")
                sleep_seconds = 30
            time.sleep(sleep_seconds)

    def run(self) -> None:
        me = self.api_request("getMe")
        self.bot_username = str(me.get("username", ""))
        log(
            "Gas price watchdog ready "
            f"(bot=@{self.bot_username}, authorized_chat={self.authorized_chat_id or 'unset'}, "
            f"interval={self.settings.poll_interval_minutes}m, watches={len(self.watches)})"
        )

        try:
            self.set_bot_commands()
            self.set_bot_profile()
            log("Bot profile and commands registered")
        except Exception as exc:  # noqa: BLE001
            log(f"Could not register bot profile: {exc}")

        if self.settings.startup_notification and self.authorized_chat_id:
            try:
                self.send_message(
                    "\n".join(
                        [
                            "<b>Gasofa Watchdog iniciado</b>",
                            format_pre_block(
                                [
                                    ("Bot", f"@{self.bot_username}"),
                                    ("Intervalo", f"{self.settings.poll_interval_minutes} min"),
                                    ("Vigiladas", str(len(self.watches))),
                                ]
                            ),
                            "Usa <code>/start</code> para abrir el menu.",
                        ]
                    ),
                    chat_id=self.authorized_chat_id,
                )
            except Exception as exc:  # noqa: BLE001
                log(f"Could not send startup message: {exc}")

        telegram_thread = threading.Thread(target=self.telegram_loop, name="telegram-loop", daemon=True)
        telegram_thread.start()
        self.price_loop()


def main() -> None:
    GasPriceWatchdogBot().run()


if __name__ == "__main__":
    main()
