import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import random
import re
import time
import traceback
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote, urlencode, urlparse

from alerta_telegram import enviar_alerta, escapar_html
from curl_cffi.requests import AsyncSession
from parser import parse_vtex_product

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("vtex-scraper")

PAGE_SIZE = 50
VTEX_HARD_LIMIT = 2500
SUPABASE_FREE_LIMIT_MB = 500.0
AR_TZ = timezone(timedelta(hours=-3))

# =========================================================================
# DICCIONARIO DE VARIANTES DE UNIDADES DE PRESENTACIÓN -> UNIDAD ESTÁNDAR
# =========================================================================
UNIDADES_PRESENTACION: Dict[str, str] = {
    # Masa / Peso
    "g": "g",
    "gr": "g",
    "grs": "g",
    "grm": "g",
    "grms": "g",
    "gramo": "g",
    "gramos": "g",
    "kg": "kg",
    "kgs": "kg",
    "kilo": "kg",
    "kilos": "kg",
    "kilogramo": "kg",
    "kilogramos": "kg",
    "kl": "kg",
    "kls": "kg",
    "mg": "mg",
    "mgs": "mg",
    "miligramo": "mg",
    "miligramos": "mg",
    "oz": "oz",
    "onza": "oz",
    "onzas": "oz",
    "lb": "lb",
    "lbs": "lb",
    "libra": "lb",
    "libras": "lb",

    # Volumen / Líquidos
    "ml": "ml",
    "mls": "ml",
    "mililitro": "ml",
    "mililitros": "ml",
    "cc": "cc",
    "cm3": "cc",
    "cm³": "cc",
    "l": "l",
    "lt": "l",
    "lts": "l",
    "ltr": "l",
    "ltrs": "l",
    "litro": "l",
    "litros": "l",
    "gal": "gal",
    "galon": "gal",
    "galones": "gal",

    # Unidades / Conteo / Formatos discretos
    "un": "un",
    "u": "un",
    "ud": "un",
    "uds": "un",
    "uni": "un",
    "unid": "un",
    "unidad": "un",
    "unidades": "un",
    "pza": "pza",
    "pzas": "pza",
    "pieza": "pza",
    "piezas": "pza",
    "par": "par",
    "pares": "par",
    "sobre": "sobres",
    "sobres": "sobres",
    "saquito": "saquitos",
    "saquitos": "saquitos",
    "capsula": "capsulas",
    "capsulas": "capsulas",
    "cápsula": "capsulas",
    "cápsulas": "capsulas",
    "comprimido": "comprimidos",
    "comprimidos": "comprimidos",
    "comp": "comprimidos",
    "tableta": "tabletas",
    "tabletas": "tabletas",
    "rollo": "rollos",
    "rollos": "rollos",
    "pano": "panos",
    "panos": "panos",
    "paño": "panos",
    "paños": "panos",
    "hoja": "hojas",
    "hojas": "hojas",
    "dosis": "dosis",
    "lavado": "lavados",
    "lavados": "lavados",

    # Longitud / Dimensiones
    "m": "m",
    "mt": "m",
    "mts": "m",
    "metro": "m",
    "metros": "m",
    "cm": "cm",
    "cms": "cm",
    "centimetro": "cm",
    "centimetros": "cm",
    "centímetro": "cm",
    "centímetros": "cm",
    "mm": "mm",
    "mms": "mm",
    "milimetro": "mm",
    "milimetros": "mm",
    "milímetro": "mm",
    "milímetros": "mm",
    "pulg": "pulg",
    "pulgada": "pulg",
    "pulgadas": "pulg",
}

UNIDADES_FISICAS: Set[str] = {
    "g", "kg", "mg", "oz", "lb", "ml", "cc", "l", "gal", "m", "cm", "mm", "pulg"
}

_UNIT_VARIANTS_SORTED = sorted(UNIDADES_PRESENTACION.keys(), key=len, reverse=True)
_UNIT_PATTERN = "|".join(re.escape(u) for u in _UNIT_VARIANTS_SORTED)

PRESENTACION_REGEX = re.compile(
    rf"(?i)(?:(?<![a-zA-Z0-9áéíóúñ])|\d\s*[x×]\s*)(?:[x×]\s*)?(\d+(?:[.,]\d+)?)\s*({_UNIT_PATTERN})\.?(?=$|[\s\-\)\]/,;:+])"
)


def limpiar_nombre_producto(nombre: str) -> str:
    """Limpia 'Sin Atributo', colas truncadas, sufijos técnicos VTEX y caracteres basura del nombre."""
    if not nombre:
        return ""
    s = str(nombre).strip()

    # 1. Normalizar apóstrofos mal codificados (Bell´s -> Bell's)
    s = s.replace("´", "'").replace("`", "'")

    # 2. Quitar guiones, puntos o símbolos al inicio (- Aceite...)
    s = re.sub(r"^[\s\-\*\•\.\,\;\:\/]+", "", s)

    # 3. Eliminar repeticiones de "Sin Atributo" y colas cortadas al final ("Sin Atr", "Sin A", "Sin")
    s = re.sub(r"(?i)\bsin\s+atributos?\b", " ", s)
    s = re.sub(r"(?i)\s+\bsin(?:\s+a(?:t(?:r(?:i(?:b(?:u(?:t(?:o(?:s)?)?)?)?)?)?)?)?)?\s*$", "", s)

    # 4. Quitar sufijos técnicos de empaque/unidad VTEX (-paq-lt.-1, -bot-cc.-500, -pet-lt.-0.9, -aer-gr.-120)
    pkg_units = (
        r"(?:paq|pet|bot|lat|lata|aer|fco|caja|bolsa|sachet|doypack|pote|bidon|est|pack|"
        r"un|u|lt|lts|ltr|ltrs|ml|cc|gr|grs|kg|g|l|m|cm|mm)"
    )
    s = re.sub(rf"(?i)(?:-{pkg_units}\.?)+-[0-9]+(?:[\.,][0-9]+)?\s*$", "", s)

    # 5. Separar atributos pegados con guion detrás de medida (X500cc-extra Virgen-marcante -> X500cc extra Virgen marcante)
    s = re.sub(
        r"(?i)(\d\s*(?:ml|cc|gr|grs|kg|g|lt|lts|ltr|ltrs|l|un|u))((?:-[a-záéíóúñ\s]{2,})+)$",
        lambda m: m.group(1) + m.group(2).replace("-", " "),
        s,
    )
    s = re.sub(r"(?i)-(oliva|extra\s+virgen|marcante|suave|puro|clasico|light)\s*$", r" \1", s)

    # 6. Quitar etiquetas de metadatos VTEX concatenadas ("Presentacion", "Agregados")
    s = re.sub(r"(?i)\b(?:presentaci[oó]n|agregados)\b\s*\+?", " ", s)

    # 7. Espaciado limpio en '+' y colapso de espacios dobles
    s = re.sub(r"\s*\+\s*", " + ", s)
    s = re.sub(r"\s{2,}", " ", s).strip()

    # 8. Deduplicar palabras idénticas consecutivas ("Oliva Oliva" -> "Oliva")
    s = re.sub(r"(?i)\b([a-záéíóúñü]{3,})\s+\1\b", r"\1", s)

    # 9. Limpiar puntuación o guiones residuales al final
    s = re.sub(r"[\s\-\+\,\;\:\/\.]+$", "", s).strip()

    return s


def _normalizar_numero_presentacion(raw_num: str) -> str:
    num_str = raw_num.replace(",", ".").strip()
    try:
        val = float(num_str)
        if val <= 0:
            return ""
        if val.is_integer():
            return str(int(val))
        return f"{val:g}"
    except ValueError:
        return ""


def extraer_presentacion_unidad(nombre: str) -> Tuple[Optional[str], Optional[str]]:
    """
    Extrae (presentacion, unidad) desde el nombre del producto.
    Ej: 'Aceite De Girasol 90 Grs' -> ('90', 'g')
    """
    if not nombre:
        return None, None

    texto = re.sub(r"(?i)\bc\.c\.?", "cc", nombre)

    matches: List[Tuple[str, str]] = []
    for m in PRESENTACION_REGEX.finditer(texto):
        num_clean = _normalizar_numero_presentacion(m.group(1))
        raw_unit = m.group(2).lower().rstrip(".")
        unit_clean = UNIDADES_PRESENTACION.get(raw_unit)
        if num_clean and unit_clean:
            matches.append((num_clean, unit_clean))

    if not matches:
        return None, None

    # Priorizar unidades físicas (g, kg, ml, cc, l, etc.) sobre conteo de pack ("X 2 Un")
    fisicas = [pair for pair in matches if pair[1] in UNIDADES_FISICAS]
    if fisicas:
        return fisicas[-1]

    return matches[-1]


def ahora_ar() -> datetime:
    return datetime.now(AR_TZ)


def formato_hora(dt: datetime) -> str:
    return dt.strftime("%d/%m/%Y %H:%M:%S")


def formato_duracion(segundos: float) -> str:
    mins, secs = divmod(int(segundos), 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}h {mins}m {secs}s"
    return f"{mins}m {secs}s"


def formato_pesos(valor: float) -> str:
    entero = f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"${entero}"


def limpiar_y_validar_ean(raw_ean: Optional[str]) -> Optional[str]:
    """Valida longitud GS1 (8, 12, 13 o 14 dígitos), descarta ceros de relleno y verifica el dígito de control."""
    if not raw_ean:
        return None
    clean = re.sub(r"\s+", "", str(raw_ean).strip())
    if not clean.isdigit() or len(clean) not in (8, 12, 13, 14):
        return None
    if clean.startswith("00000") or len(set(clean)) == 1:
        return None

    total = 0
    for idx, ch in enumerate(reversed(clean[:-1]), start=1):
        total += int(ch) * (3 if idx % 2 == 1 else 1)

    digito_esperado = (10 - (total % 10)) % 10
    if digito_esperado != int(clean[-1]):
        return None

    return clean


def normalize_category_input(raw: str) -> str:
    clean = raw.strip()
    if clean.startswith(("http://", "https://")):
        clean = urlparse(clean).path
    return clean.strip("/").lower()


def build_encoded_url(base_url: str, params: Optional[Dict[str, Any]] = None) -> str:
    if not params:
        return base_url
    query = urlencode(
        params,
        quote_via=lambda s, safe, encoding, errors: quote(
            str(s), safe="/:", encoding=encoding, errors=errors
        ),
    )
    return f"{base_url}?{query}"


def build_headers(store_url: str) -> Dict[str, str]:
    return {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "es-AR,es;q=0.9,en;q=0.8",
        "Referer": f"{store_url}/",
    }


def parse_resources_total(header_value: Optional[str]) -> Optional[int]:
    if not header_value or "/" not in header_value:
        return None
    try:
        return int(header_value.split("/")[1].strip())
    except (ValueError, IndexError):
        return None


def find_matching_subtrees(
    nodes: List[Dict[str, Any]],
    wanted: Set[str],
    chain_ids: Optional[List[str]] = None,
    chain_names: Optional[List[str]] = None,
) -> List[Tuple[Dict[str, Any], List[str], List[str]]]:
    chain_ids = chain_ids or []
    chain_names = chain_names or []
    matches: List[Tuple[Dict[str, Any], List[str], List[str]]] = []

    for node in nodes:
        node_id = str(node["id"])
        node_name = node.get("name", node_id)
        slug_path = urlparse(node.get("url", "")).path.strip("/").lower()
        cur_ids = chain_ids + [node_id]
        cur_names = chain_names + [node_name]
        path_ids = "/".join(cur_ids).lower()

        if slug_path in wanted or path_ids in wanted:
            matches.append((node, chain_ids, chain_names))
        else:
            children = node.get("children") or []
            if children:
                matches.extend(find_matching_subtrees(children, wanted, cur_ids, cur_names))

    return matches


def to_catalogo_row(parsed: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "ean": parsed["ean"],
        "nombre": parsed["name"],
        "marca": parsed["brand"],
        "cat1": parsed["categoryLevel1"],
        "cat2": parsed["categoryLevel2"],
        "cat3": parsed["categoryLevel3"],
        "presentacion": parsed.get("presentacion"),
        "unidad": parsed.get("unidad"),
    }


def to_valido_row(parsed: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "store_url": parsed["storeUrl"],
        "product_id": parsed["productId"],
        "sku_id": parsed["skuId"],
        "ean": parsed["ean"],
        "nombre": parsed["name"],
        "marca": parsed["brand"],
        "cat1": parsed["categoryLevel1"],
        "cat2": parsed["categoryLevel2"],
        "cat3": parsed["categoryLevel3"],
        "presentacion": parsed.get("presentacion"),
        "unidad": parsed.get("unidad"),
        "price": parsed["price"],
        "list_price": parsed["listPrice"],
        "discount_percent": parsed["discountPercent"],
        "price_per_unit": parsed["pricePerUnit"],
        "measurement_unit": parsed["measurementUnit"],
        "in_stock": parsed["inStock"],
        "available_quantity": parsed["availableQuantity"],
        "promotions": parsed["promotions"],
        "url": parsed["url"],
        "image": parsed["image"],
        "scraped_at": parsed["scrapedAt"],
    }


class SupabaseClient:
    def __init__(self, session: AsyncSession, url: str, key: str, store_url: str) -> None:
        self.session = session
        self.store_url = store_url
        clean_key = key.strip()
        self.base_url = url.strip().rstrip("/")
        self.headers = {
            "apikey": clean_key,
            "Content-Type": "application/json",
            "User-Agent": "VtexScraper/2.2",
        }
        if clean_key.startswith("eyJ"):
            self.headers["Authorization"] = f"Bearer {clean_key}"

    async def _post_with_retry(self, endpoint: str, payload: Any, prefer: str = "return=minimal") -> None:
        if not payload:
            return
        headers = {**self.headers, "Prefer": prefer}
        last_status = 0
        last_body = ""

        for attempt in range(1, 4):
            try:
                resp = await self.session.post(endpoint, headers=headers, json=payload)
                last_status = resp.status_code
                last_body = (resp.text or "")[:250]
                if resp.status_code in (200, 201, 204):
                    return
                log.warning(f"Supabase POST HTTP {resp.status_code} (intento {attempt}/3): {last_body}")
            except Exception as exc:
                last_body = f"{type(exc).__name__}: {exc}"
                log.warning(f"Supabase POST error de red (intento {attempt}/3): {last_body}")

            await asyncio.sleep(1.5 * attempt)

        raise RuntimeError(
            f"Error en Supabase ({endpoint.split('/rest/v1/')[-1]}) -> HTTP {last_status}: {last_body}"
        )

    async def get_db_health(self) -> Optional[Dict[str, Any]]:
        """Consulta el espacio usado en MB y total de filas llamando a get_db_health()."""
        endpoint = f"{self.base_url}/rest/v1/rpc/get_db_health"
        try:
            resp = await self.session.post(endpoint, headers=self.headers, json={})
            if resp.status_code == 200:
                return resp.json()
            log.warning(f"No se pudo leer salud de Supabase: HTTP {resp.status_code} -> {resp.text[:150]}")
        except Exception as exc:
            log.warning(f"Excepción leyendo salud de Supabase: {exc}")
        return None

    async def upsert_catalogo_completo(self, rows: List[Dict[str, Any]]) -> None:
        endpoint = f"{self.base_url}/rest/v1/catalogo_completo?on_conflict=ean"
        await self._post_with_retry(endpoint, rows, prefer="resolution=merge-duplicates,return=minimal")

    async def get_existing_valid_prices(self, product_ids: List[str]) -> Dict[str, float]:
        clean_ids = [re.sub(r"[^a-zA-Z0-9_-]", "", pid) for pid in product_ids if pid]
        if not clean_ids:
            return {}

        encoded_store = quote(self.store_url, safe="")
        existing: Dict[str, float] = {}

        for i in range(0, len(clean_ids), 100):
            chunk = clean_ids[i : i + 100]
            ids_csv = ",".join(chunk)
            endpoint = (
                f"{self.base_url}/rest/v1/productos_validos"
                f"?store_url=eq.{encoded_store}&product_id=in.({ids_csv})&select=product_id,price"
            )
            resp = await self.session.get(endpoint, headers=self.headers)
            if resp.status_code == 200:
                for row in resp.json():
                    if row.get("price") is not None:
                        existing[str(row["product_id"])] = float(row["price"])
            elif resp.status_code in (401, 402, 403, 500, 503):
                raise RuntimeError(
                    f"Error leyendo precios en Supabase -> HTTP {resp.status_code}: {resp.text[:200]}"
                )
        return existing

    async def upsert_productos_validos(self, rows: List[Dict[str, Any]]) -> None:
        endpoint = f"{self.base_url}/rest/v1/productos_validos?on_conflict=store_url,product_id"
        await self._post_with_retry(endpoint, rows, prefer="resolution=merge-duplicates,return=minimal")

    async def insert_historial_precios(self, changes: List[Dict[str, Any]]) -> None:
        endpoint = f"{self.base_url}/rest/v1/historial_precios"
        await self._post_with_retry(endpoint, changes, prefer="return=minimal")

    async def get_today_price_changes(self, start_of_day_utc_iso: str) -> List[Dict[str, Any]]:
        encoded_store = quote(self.store_url, safe="")
        encoded_ts = quote(start_of_day_utc_iso, safe="")
        endpoint = (
            f"{self.base_url}/rest/v1/historial_precios"
            f"?store_url=eq.{encoded_store}&fecha_cambio=gte.{encoded_ts}"
            f"&select=cat1,cat2,tipo_cambio,variacion_pct,diferencia,nombre,precio_anterior,precio_nuevo"
        )
        headers = {**self.headers, "Range": "0-9999"}
        resp = await self.session.get(endpoint, headers=headers)
        if resp.status_code in (200, 206):
            return resp.json()
        log.warning(f"No se pudo leer historial_precios del día: HTTP {resp.status_code}")
        return []

    async def get_cycle_state(self, scraper_id: str, today_str: str) -> Tuple[Set[str], bool]:
        endpoint = f"{self.base_url}/rest/v1/scraper_state?scraper_id=eq.{scraper_id}&select=*"
        resp = await self.session.get(endpoint, headers=self.headers)
        if resp.status_code == 200:
            data = resp.json()
            if data and data[0].get("cycle_date") == today_str:
                row = data[0]
                return set(row.get("completed_paths") or []), bool(row.get("is_complete"))
        elif resp.status_code != 200:
            raise RuntimeError(
                f"No se pudo leer scraper_state en Supabase -> HTTP {resp.status_code}: {resp.text[:200]}"
            )

        await self.save_cycle_state(scraper_id, today_str, set(), False)
        return set(), False

    async def save_cycle_state(
        self,
        scraper_id: str,
        today_str: str,
        completed_paths: Set[str],
        is_complete: bool,
    ) -> None:
        endpoint = f"{self.base_url}/rest/v1/scraper_state?on_conflict=scraper_id"
        payload = {
            "scraper_id": scraper_id,
            "cycle_date": today_str,
            "completed_paths": sorted(completed_paths),
            "is_complete": is_complete,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        await self._post_with_retry(endpoint, payload, prefer="resolution=merge-duplicates,return=minimal")


class VtexDualScraperEngine:
    def __init__(
        self,
        session: AsyncSession,
        db: SupabaseClient,
        store_url: str,
        scraper_id: str,
        scraper_name: str,
        proxy_url: Optional[str],
        semaphore: asyncio.Semaphore,
        max_concurrency: int,
        max_items: int,
        max_run_seconds: int,
        min_price_change_pct: float,
    ) -> None:
        self.session = session
        self.db = db
        self.store_url = store_url.rstrip("/")
        self.scraper_id = scraper_id
        self.scraper_name = scraper_name
        self.proxy_url = proxy_url
        self.semaphore = semaphore
        self.max_concurrency = max_concurrency
        self.max_items = max_items
        self.max_run_seconds = max_run_seconds
        self.min_price_change_pct = min_price_change_pct
        self.start_monotonic = time.monotonic()

        self.seen_product_ids: Set[str] = set()
        self.seen_eans: Set[str] = set()

        self.catalogo_saved_count = 0
        self.sin_ean_count = 0
        self.valid_new_count = 0
        self.valid_updated_count = 0
        self.price_changes: List[Dict[str, Any]] = []

        self.http_errors = 0
        self.blocked_403_count = 0
        self.push_lock = asyncio.Lock()

    @property
    def total_valid_saved(self) -> int:
        return self.valid_new_count + self.valid_updated_count

    def time_budget_exceeded(self) -> bool:
        return self.max_run_seconds > 0 and (time.monotonic() - self.start_monotonic) >= self.max_run_seconds

    def limit_reached(self) -> bool:
        return (self.max_items > 0 and self.total_valid_saved >= self.max_items) or self.time_budget_exceeded()

    async def request_json(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        retries: int = 4,
    ) -> Tuple[Any, Optional[int]]:
        request_url = build_encoded_url(f"{self.store_url}{endpoint}", params)
        headers = build_headers(self.store_url)
        proxies = {"http": self.proxy_url, "https": self.proxy_url} if self.proxy_url else None

        for attempt in range(1, retries + 1):
            try:
                async with self.semaphore:
                    resp = await self.session.get(
                        request_url,
                        headers=headers,
                        proxies=proxies,
                    )

                if resp.status_code in (200, 206):
                    total = parse_resources_total(resp.headers.get("resources"))
                    try:
                        return resp.json(), total
                    except Exception:
                        log.warning(f"Respuesta no-JSON en {endpoint} (intento {attempt}/{retries})")
                        await asyncio.sleep(2.0)
                        continue

                if resp.status_code in (403, 429, 500, 502, 503, 504):
                    self.http_errors += 1
                    if resp.status_code == 403:
                        self.blocked_403_count += 1
                    if attempt < retries:
                        wait = min(2 ** attempt + random.uniform(0.3, 1.2), 15.0)
                        log.warning(
                            f"HTTP {resp.status_code} en {endpoint} (intento {attempt}/{retries}). Reintentando en {wait:.1f}s..."
                        )
                        await asyncio.sleep(wait)
                    else:
                        log.warning(f"HTTP {resp.status_code} en {endpoint} (reintentos agotados).")
                    continue

                self.http_errors += 1
                err_body = (resp.text or "")[:200].strip()
                log.warning(f"HTTP {resp.status_code} en {request_url} -> {err_body}")
                return None, None

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.http_errors += 1
                wait = min(2 ** attempt + random.uniform(0.3, 1.2), 15.0)
                log.warning(f"Error de red ({type(exc).__name__}) en {endpoint} (intento {attempt}/{retries})")
                await asyncio.sleep(wait)

        return None, None

    async def save_batch(self, raw_products: List[Dict[str, Any]], query_context: str) -> int:
        if not raw_products:
            return 0

        async with self.push_lock:
            catalogo_by_ean: Dict[str, Dict[str, Any]] = {}
            validos_batch: List[Dict[str, Any]] = []

            for raw in raw_products:
                parsed = parse_vtex_product(
                    raw,
                    store_url=self.store_url,
                    query_context=query_context,
                    include_raw=False,
                )
                if not parsed:
                    continue

                pid = parsed["productId"]
                if pid in self.seen_product_ids:
                    continue
                self.seen_product_ids.add(pid)

                # 1. Limpieza de nombre + extracción de presentación y unidad
                nombre_limpio = limpiar_nombre_producto(parsed.get("name") or "")
                parsed["name"] = nombre_limpio
                presentacion, unidad = extraer_presentacion_unidad(nombre_limpio)
                parsed["presentacion"] = presentacion
                parsed["unidad"] = unidad

                # 2. Validación de EAN GS1
                ean_valido = limpiar_y_validar_ean(parsed.get("ean"))
                parsed["ean"] = ean_valido

                if ean_valido:
                    if ean_valido not in self.seen_eans:
                        self.seen_eans.add(ean_valido)
                        catalogo_by_ean[ean_valido] = to_catalogo_row(parsed)
                else:
                    self.sin_ean_count += 1

                price = parsed.get("price")
                if parsed.get("inStock") and price is not None and price > 0:
                    if self.max_items <= 0 or (self.total_valid_saved + len(validos_batch)) < self.max_items:
                        validos_batch.append(to_valido_row(parsed))

            if catalogo_by_ean:
                catalogo_rows = list(catalogo_by_ean.values())
                await self.db.upsert_catalogo_completo(catalogo_rows)
                self.catalogo_saved_count += len(catalogo_rows)

            if validos_batch:
                existing_prices = await self.db.get_existing_valid_prices(
                    [r["product_id"] for r in validos_batch]
                )

                nuevos = 0
                actualizados = 0
                cambios_lote: List[Dict[str, Any]] = []
                ahora_iso = datetime.now(timezone.utc).isoformat()

                for row in validos_batch:
                    pid = row["product_id"]
                    new_price = round(float(row["price"]), 2)

                    if pid not in existing_prices:
                        nuevos += 1
                    else:
                        actualizados += 1
                        old_price = round(float(existing_prices[pid]), 2)
                        if old_price > 0 and new_price != old_price:
                            diff = round(new_price - old_price, 2)
                            pct = round((diff / old_price) * 100.0, 2)
                            if abs(pct) >= self.min_price_change_pct:
                                cambios_lote.append(
                                    {
                                        "store_url": self.store_url,
                                        "product_id": pid,
                                        "ean": row["ean"],
                                        "nombre": row["nombre"],
                                        "marca": row["marca"],
                                        "cat1": row["cat1"],
                                        "cat2": row["cat2"],
                                        "cat3": row["cat3"],
                                        "precio_anterior": old_price,
                                        "precio_nuevo": new_price,
                                        "diferencia": diff,
                                        "variacion_pct": pct,
                                        "tipo_cambio": "AUMENTO" if diff > 0 else "BAJA",
                                        "fecha_cambio": ahora_iso,
                                    }
                                )

                if cambios_lote:
                    await self.db.insert_historial_precios(cambios_lote)
                    self.price_changes.extend(cambios_lote)

                await self.db.upsert_productos_validos(validos_batch)
                self.valid_new_count += nuevos
                self.valid_updated_count += actualizados

            return len(validos_batch)

    async def paginate_query(
        self,
        base_params: Dict[str, Any],
        query_context: str,
        max_offset: int = VTEX_HARD_LIMIT,
    ) -> int:
        endpoint = "/api/catalog_system/pub/products/search"
        first_params = {**base_params, "_from": 0, "_to": PAGE_SIZE - 1}
        data, total_resources = await self.request_json(endpoint, first_params)
        if not isinstance(data, list) or not data:
            return 0

        saved_total = await self.save_batch(data, query_context)
        if len(data) < PAGE_SIZE:
            return saved_total

        effective_limit = min(max_offset, total_resources) if total_resources is not None else max_offset
        offsets = list(range(PAGE_SIZE, effective_limit, PAGE_SIZE))

        for i in range(0, len(offsets), self.max_concurrency):
            chunk = offsets[i : i + self.max_concurrency]

            async def fetch_page(from_idx: int) -> int:
                to_idx = min(from_idx + PAGE_SIZE - 1, VTEX_HARD_LIMIT - 1)
                params = {**base_params, "_from": from_idx, "_to": to_idx}
                page_data, _ = await self.request_json(endpoint, params)
                if isinstance(page_data, list) and page_data:
                    return await self.save_batch(page_data, query_context)
                return 0

            counts = await asyncio.gather(*(fetch_page(offset) for offset in chunk))
            saved_total += sum(counts)

        return saved_total

    async def get_category_tree(self) -> List[Dict[str, Any]]:
        cache_file = Path(__file__).with_name(f"categories_{self.scraper_id}.json")
        if cache_file.exists():
            try:
                return json.loads(cache_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        data, _ = await self.request_json("/api/catalog_system/pub/category/tree/3")
        return data if isinstance(data, list) else []

    async def get_category_count(self, path_ids: str) -> int:
        _, total = await self.request_json(
            "/api/catalog_system/pub/products/search",
            {"fq": f"C:{path_ids}", "_from": 0, "_to": 0},
        )
        return total or 0

    async def gather_leaf_categories(
        self,
        nodes: List[Dict[str, Any]],
        chain_ids: Optional[List[str]] = None,
        chain_names: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        chain_ids = chain_ids or []
        chain_names = chain_names or []
        leaves: List[Dict[str, Any]] = []

        candidates = []
        for node in nodes:
            node_id = str(node["id"])
            node_name = node.get("name", node_id)
            slug_path = urlparse(node.get("url", "")).path.strip("/")
            candidates.append(
                {
                    "node": node,
                    "path_ids": "/".join(chain_ids + [node_id]),
                    "path_name": " > ".join(chain_names + [node_name]),
                    "slug_path": slug_path,
                    "chain_ids": chain_ids + [node_id],
                    "chain_names": chain_names + [node_name],
                }
            )

        counts = await asyncio.gather(*(self.get_category_count(c["path_ids"]) for c in candidates))

        for cand, count in zip(candidates, counts):
            if count == 0:
                continue
            children = cand["node"].get("children") or []
            if count > VTEX_HARD_LIMIT and children:
                sub_leaves = await self.gather_leaf_categories(
                    children, cand["chain_ids"], cand["chain_names"]
                )
                leaves.extend(sub_leaves)
            else:
                leaves.append(
                    {
                        "path_ids": cand["path_ids"],
                        "path_name": cand["path_name"],
                        "slug_path": cand["slug_path"],
                        "count": count,
                    }
                )

        return leaves

    async def scrape_category_leaf(self, leaf: Dict[str, Any]) -> None:
        base_params = {"fq": f"C:{leaf['path_ids']}"}
        ctx = f"category:{leaf['path_name']}"

        if leaf["count"] <= VTEX_HARD_LIMIT:
            await self.paginate_query(base_params, ctx)
        else:
            log.info(
                f"Categoría '{leaf['path_name']}' tiene {leaf['count']} ítems (>2500). Doble barrido ASC/DESC."
            )
            await self.paginate_query({**base_params, "O": "OrderByPriceASC"}, ctx)
            await self.paginate_query({**base_params, "O": "OrderByPriceDESC"}, ctx)

    async def notificar_cambios_de_precio(self) -> None:
        if not self.price_changes:
            return

        ordenados = sorted(
            self.price_changes,
            key=lambda x: abs(float(x["variacion_pct"])),
            reverse=True,
        )

        page_size = 20
        total_paginas = (len(ordenados) + page_size - 1) // page_size

        for page_idx in range(total_paginas):
            bloque = ordenados[page_idx * page_size : (page_idx + 1) * page_size]
            lineas = [
                f"💸 <b>CAMBIOS DE PRECIO DETECTADOS - {escapar_html(self.scraper_name)}</b> "
                f"({page_idx + 1}/{total_paginas})\n"
            ]

            for item in bloque:
                es_aumento = item["diferencia"] > 0
                icono = "📈" if es_aumento else "📉"
                signo = "+" if es_aumento else ""
                ean_txt = f" | EAN: <code>{escapar_html(item['ean'])}</code>" if item.get("ean") else ""
                cat_txt = escapar_html(item.get("cat1") or "Sin categoría")
                nombre_txt = escapar_html((item.get("nombre") or "")[:65])

                lineas.append(
                    f"{icono} <b>{signo}{item['variacion_pct']}%</b> | {nombre_txt}\n"
                    f"   {formato_pesos(item['precio_anterior'])} → <b>{formato_pesos(item['precio_nuevo'])}</b> "
                    f"({signo}{formato_pesos(item['diferencia'])}) | <i>{cat_txt}</i>{ean_txt}"
                )

            enviar_alerta("\n".join(lineas))
            if page_idx + 1 < total_paginas:
                await asyncio.sleep(1.5)

    async def notificar_resumen_diario_categorias(self, dt_inicio_ar: datetime) -> None:
        inicio_dia_ar = dt_inicio_ar.replace(hour=0, minute=0, second=0, microsecond=0)
        inicio_dia_utc = inicio_dia_ar.astimezone(timezone.utc).isoformat()

        cambios_hoy = await self.db.get_today_price_changes(inicio_dia_utc)
        fecha_str = dt_inicio_ar.strftime("%d/%m/%Y")

        if not cambios_hoy:
            enviar_alerta(
                f"📊 <b>RESUMEN DIARIO DE AUMENTOS POR CATEGORÍA</b>\n"
                f"🏪 Tienda: <b>{escapar_html(self.scraper_name)}</b> ({fecha_str})\n\n"
                f"✅ No se registraron variaciones de precio en el día de hoy."
            )
            return

        stats_cat: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {"aumentos": 0, "bajas": 0, "pcts_aumento": [], "max_aumento": 0.0}
        )

        total_aumentos = 0
        total_bajas = 0
        todos_pcts_aumento: List[float] = []

        for c in cambios_hoy:
            cat = (c.get("cat1") or "Sin categoría").strip()
            pct = float(c.get("variacion_pct") or 0.0)
            if c.get("tipo_cambio") == "AUMENTO":
                stats_cat[cat]["aumentos"] += 1
                stats_cat[cat]["pcts_aumento"].append(pct)
                if pct > stats_cat[cat]["max_aumento"]:
                    stats_cat[cat]["max_aumento"] = pct
                total_aumentos += 1
                todos_pcts_aumento.append(pct)
            else:
                stats_cat[cat]["bajas"] += 1
                total_bajas += 1

        categorias_ordenadas = sorted(
            stats_cat.items(),
            key=lambda kv: (kv[1]["aumentos"], kv[1]["max_aumento"]),
            reverse=True,
        )

        prom_general = round(sum(todos_pcts_aumento) / len(todos_pcts_aumento), 2) if todos_pcts_aumento else 0.0

        lineas = [
            "📊 <b>RESUMEN DIARIO DE AUMENTOS POR CATEGORÍA</b>",
            f"🏪 <b>{escapar_html(self.scraper_name)}</b> | 📅 {fecha_str}",
            f"📈 Total aumentos: <b>{total_aumentos}</b> (prom. <b>+{prom_general}%</b>) | 📉 Bajas: <b>{total_bajas}</b>\n",
        ]

        for cat, data in categorias_ordenadas:
            if data["aumentos"] > 0:
                prom_cat = round(sum(data["pcts_aumento"]) / len(data["pcts_aumento"]), 2)
                bajas_str = f" | 📉 {data['bajas']} bajas" if data["bajas"] > 0 else ""
                lineas.append(
                    f"• <b>{escapar_html(cat)}</b>: <b>{data['aumentos']}</b> aumentos "
                    f"(prom. <b>+{prom_cat}%</b>, máx. +{data['max_aumento']}%){bajas_str}"
                )
            elif data["bajas"] > 0:
                lineas.append(f"• <b>{escapar_html(cat)}</b>: 0 aumentos | 📉 <b>{data['bajas']}</b> bajas")

        enviar_alerta("\n".join(lineas))

    async def evaluar_salud_sistema(self) -> str:
        """Verifica espacio en Supabase y devuelve línea de estado + envía alerta si está cerca del límite."""
        health = await self.db.get_db_health()
        if not health:
            return "🗄️ <b>Supabase:</b> No se pudo consultar tamaño de DB"

        db_mb = float(health.get("db_mb") or 0.0)
        pct_uso = round((db_mb / SUPABASE_FREE_LIMIT_MB) * 100.0, 1)
        cat_rows = health.get("catalogo_rows", "?")
        val_rows = health.get("validos_rows", "?")
        hist_rows = health.get("historial_rows", "?")

        if pct_uso >= 90.0:
            enviar_alerta(
                f"🚨 <b>ALERTA CRÍTICA DE ESPACIO EN SUPABASE ({pct_uso}%)</b>\n"
                f"🗄️ Uso actual: <b>{db_mb} MB / {int(SUPABASE_FREE_LIMIT_MB)} MB</b>\n"
                f"📚 Catálogo completo: {cat_rows} filas\n"
                f"✅ Productos válidos: {val_rows} filas\n"
                f"💲 Historial precios: {hist_rows} filas\n\n"
                f"⚠️ <b>Acción requerida:</b> Supabase bloqueará escrituras al llegar a 500 MB. "
                f"Descarga tus tablas o limpia registros antiguos de <code>historial_precios</code>."
            )
        elif pct_uso >= 75.0:
            enviar_alerta(
                f"⚠️ <b>ADVERTENCIA DE ESPACIO EN SUPABASE ({pct_uso}%)</b>\n"
                f"🗄️ Uso actual: <b>{db_mb} MB / {int(SUPABASE_FREE_LIMIT_MB)} MB</b>\n"
                f"💲 Historial precios: {hist_rows} filas | Válidos: {val_rows} filas"
            )

        return (
            f"🗄️ <b>Supabase:</b> {db_mb} MB / {int(SUPABASE_FREE_LIMIT_MB)} MB ({pct_uso}%) | "
            f"Maestros: {cat_rows} | Válidos: {val_rows}"
        )

    async def run(self, mode: str, categories_filter: List[str]) -> None:
        dt_inicio = ahora_ar()
        today_ar = dt_inicio.strftime("%Y-%m-%d")

        completed_paths, is_complete = await self.db.get_cycle_state(self.scraper_id, today_ar)
        if is_complete:
            log.info(f"✅ Ciclo '{self.scraper_id}' para {today_ar} ya está completado. Saliendo.")
            return

        tree = await self.get_category_tree()
        if not tree:
            enviar_alerta(
                f"🚨 <b>FALLO EN ORIGEN (VTEX) - {escapar_html(self.scraper_name)}</b>\n"
                f"🕒 {formato_hora(dt_inicio)}\n"
                f"🌐 URL: <code>{escapar_html(self.store_url)}</code>\n"
                f"❌ No se pudo descargar el árbol de categorías (posible bloqueo WAF/IP o caída de la tienda)."
            )
            return

        if mode == "categories" and categories_filter:
            wanted = {normalize_category_input(t) for t in categories_filter if t.strip()}
            matched = find_matching_subtrees(tree, wanted)
            leaves: List[Dict[str, Any]] = []
            for node, p_ids, p_names in matched:
                leaves.extend(await self.gather_leaf_categories([node], p_ids, p_names))
        else:
            leaves = await self.gather_leaf_categories(tree)

        if not leaves:
            enviar_alerta(
                f"⚠️ <b>ALERTA DE EXTRACCIÓN - {escapar_html(self.scraper_name)}</b>\n"
                f"🕒 {formato_hora(dt_inicio)}\n"
                f"❌ El árbol descargó pero todas las categorías devolvieron 0 productos (posible bloqueo 403 en búsqueda)."
            )
            return

        pending = [leaf for leaf in leaves if leaf["path_ids"] not in completed_paths]

        enviar_alerta(
            f"🚀 <b>INICIO SCRAPER: {escapar_html(self.scraper_name)}</b>\n"
            f"🌐 Tienda: <code>{escapar_html(self.store_url)}</code>\n"
            f"🕒 Empezó: <b>{formato_hora(dt_inicio)}</b>\n"
            f"📂 Estado del día: <b>{len(completed_paths)}/{len(leaves)}</b> ramas listas ({len(pending)} pendientes)"
        )

        for idx, leaf in enumerate(pending, start=1):
            if self.limit_reached():
                log.info("⏱️ Tiempo de lote cumplido. Cortando limpio para el próximo disparo.")
                break

            log.info(f"[{idx}/{len(pending)}] Extrayendo '{leaf['path_name']}' (~{leaf['count']} ítems)...")
            await self.scrape_category_leaf(leaf)
            completed_paths.add(leaf["path_ids"])
            await self.db.save_cycle_state(self.scraper_id, today_ar, completed_paths, False)

            await asyncio.sleep(random.uniform(0.5, 1.5))

        ciclo_terminado = len(completed_paths) >= len(leaves)
        if ciclo_terminado:
            await self.db.save_cycle_state(self.scraper_id, today_ar, completed_paths, True)

        await self.notificar_cambios_de_precio()
        linea_salud_db = await self.evaluar_salud_sistema()

        dt_fin = ahora_ar()
        duracion = formato_duracion(time.monotonic() - self.start_monotonic)
        porcentaje = round((len(completed_paths) / len(leaves)) * 100, 1) if leaves else 100.0

        aumentos_lote = sum(1 for c in self.price_changes if c["diferencia"] > 0)
        bajas_lote = sum(1 for c in self.price_changes if c["diferencia"] < 0)

        estado_texto = (
            "🎉 <b>¡CATÁLOGO DIARIO COMPLETADO AL 100%!</b>"
            if ciclo_terminado
            else f"⏳ <b>Lote pausado</b> (quedan {len(leaves) - len(completed_paths)} ramas para el próximo disparo)"
        )

        alerta_errores = ""
        if self.http_errors > 0:
            alerta_errores = (
                f"\n⚠️ <b>Red/WAF:</b> {self.http_errors} reintentos "
                f"({self.blocked_403_count} bloqueos HTTP 403)"
            )

        enviar_alerta(
            f"🏁 <b>FIN LOTE: {escapar_html(self.scraper_name)}</b>\n"
            f"🕒 Inicio: {formato_hora(dt_inicio)}\n"
            f"🕓 Fin: <b>{formato_hora(dt_fin)}</b> (Duración: <b>{duracion}</b>)\n\n"
            f"📚 <b>Base Completa (EAN):</b> {self.catalogo_saved_count} procesados ({self.sin_ean_count} sin EAN)\n"
            f"✅ <b>Base Válidos (Stock+Precio):</b> {self.valid_new_count} nuevos | {self.valid_updated_count} actualizados\n"
            f"💲 <b>Cambios de precio:</b> {len(self.price_changes)} (📈 {aumentos_lote} subas | 📉 {bajas_lote} bajas)\n"
            f"📊 Progreso hoy: <b>{len(completed_paths)}/{len(leaves)} ({porcentaje}%)</b>\n"
            f"{linea_salud_db}"
            f"{alerta_errores}\n\n"
            f"{estado_texto}"
        )

        if ciclo_terminado:
            await asyncio.sleep(1.0)
            await self.notificar_resumen_diario_categorias(dt_inicio)


async def main() -> None:
    store_url = os.getenv("STORE_URL", "https://diaonline.supermercadosdia.com.ar").strip().rstrip("/")
    scraper_id = os.getenv("SCRAPER_ID", "diaonline_full").strip()
    scraper_name = os.getenv("SCRAPER_NAME", "Diaonline Argentina").strip()

    try:
        supabase_url = os.environ["SUPABASE_URL"]
        supabase_key = os.environ["SUPABASE_SERVICE_KEY"]
        proxy_url = os.getenv("PROXY_URL") or None

        mode = os.getenv("SCRAPER_MODE", "full_catalog")
        categories_raw = os.getenv("CATEGORIES", "")
        categories_filter = [c.strip() for c in categories_raw.split(",") if c.strip()]
        max_items = int(os.getenv("MAX_ITEMS") or "0")
        max_concurrency = max(1, min(int(os.getenv("MAX_CONCURRENCY") or "3"), 10))
        max_run_seconds = int(os.getenv("MAX_RUN_SECONDS") or "720")
        min_price_change_pct = float(os.getenv("MIN_PRICE_CHANGE_PCT") or "0")

        semaphore = asyncio.Semaphore(max_concurrency)

        async with (
            AsyncSession(impersonate="chrome", timeout=45) as scraper_session,
            AsyncSession(timeout=30) as db_session,
        ):
            db = SupabaseClient(
                session=db_session,
                url=supabase_url,
                key=supabase_key,
                store_url=store_url,
            )
            engine = VtexDualScraperEngine(
                session=scraper_session,
                db=db,
                store_url=store_url,
                scraper_id=scraper_id,
                scraper_name=scraper_name,
                proxy_url=proxy_url,
                semaphore=semaphore,
                max_concurrency=max_concurrency,
                max_items=max_items,
                max_run_seconds=max_run_seconds,
                min_price_change_pct=min_price_change_pct,
            )
            await engine.run(mode=mode, categories_filter=categories_filter)

    except Exception as exc:
        err_trace = traceback.format_exc()[-700:]
        origen = "SUPABASE / BASE DE DATOS" if "Supabase" in str(exc) else "EJECUCIÓN PYTHON"
        enviar_alerta(
            f"💥 <b>FALLO EN {origen} - {escapar_html(scraper_name)}</b>\n"
            f"🕒 {formato_hora(ahora_ar())}\n"
            f"<pre>{escapar_html(err_trace)}</pre>"
        )
        raise


if __name__ == "__main__":
    asyncio.run(main())
