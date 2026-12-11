import asyncio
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
import unicodedata
from urllib.parse import quote, urlencode, urlparse

from alerta_telegram import enviar_alerta, escapar_html
from curl_cffi.requests import AsyncSession
from parser import parse_vtex_product

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("diaonline")

STORE_URL = "https://diaonline.supermercadosdia.com.ar"
PAGE_SIZE = 50
VTEX_HARD_LIMIT = 2500
AR_TZ = timezone(timedelta(hours=-3))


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


def to_db_row(parsed: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "store_url": parsed["storeUrl"],
        "product_id": parsed["productId"],
        "sku_id": parsed["skuId"],
        "ean": parsed["ean"],
        "reference_code": parsed["referenceCode"],
        "name": parsed["name"],
        "brand": parsed["brand"],
        "price": parsed["price"],
        "list_price": parsed["listPrice"],
        "discount_percent": parsed["discountPercent"],
        "price_per_unit": parsed["pricePerUnit"],
        "measurement_unit": parsed["measurementUnit"],
        "unit_multiplier": parsed["unitMultiplier"],
        "in_stock": parsed["inStock"],
        "available_quantity": parsed["availableQuantity"],
        "category_level_1": parsed["categoryLevel1"],
        "category_level_2": parsed["categoryLevel2"],
        "category_level_3": parsed["categoryLevel3"],
        "category_path": parsed["categoryPath"],
        "seller_name": parsed["sellerName"],
        "is_marketplace": parsed["isMarketplace"],
        "promotions": parsed["promotions"],
        "url": parsed["url"],
        "image": parsed["image"],
        "query_context": parsed["queryContext"],
        "scraped_at": parsed["scrapedAt"],
    }


class SupabaseClient:
    def __init__(self, session: AsyncSession, url: str, key: str) -> None:
        self.session = session
        clean_key = key.strip()
        self.base_url = url.strip().rstrip("/")
        self.headers = {
            "apikey": clean_key,
            "Content-Type": "application/json",
            "User-Agent": "DiaonlineScraper/1.0",
        }
        # Solo agregar Authorization Bearer si es una clave JWT legacy (eyJ...)
        if clean_key.startswith("eyJ"):
            self.headers["Authorization"] = f"Bearer {clean_key}"

    async def get_existing_product_ids(self, product_ids: List[str]) -> Set[str]:
        """Consulta cuáles product_id ya existen en Supabase para contar los nuevos con exactitud."""
        clean_ids = [re.sub(r"[^a-zA-Z0-9_-]", "", pid) for pid in product_ids if pid]
        if not clean_ids:
            return set()

        ids_csv = ",".join(clean_ids)
        encoded_store = quote(STORE_URL, safe="")
        endpoint = (
            f"{self.base_url}/rest/v1/diaonline_productos"
            f"?store_url=eq.{encoded_store}&product_id=in.({ids_csv})&select=product_id"
        )
        resp = await self.session.get(endpoint, headers=self.headers)
        if resp.status_code == 200:
            return {str(row["product_id"]) for row in resp.json()}
        return set()

    async def upsert_products(self, rows: List[Dict[str, Any]]) -> None:
        if not rows:
            return
        endpoint = f"{self.base_url}/rest/v1/diaonline_productos?on_conflict=store_url,product_id"
        headers = {**self.headers, "Prefer": "resolution=merge-duplicates,return=minimal"}

        for attempt in range(1, 4):
            resp = await self.session.post(endpoint, headers=headers, json=rows)
            if resp.status_code in (200, 201, 204):
                return
            log.warning(f"Supabase upsert HTTP {resp.status_code} (intento {attempt}/3): {resp.text[:200]}")
            await asyncio.sleep(1.5 * attempt)

        raise RuntimeError(f"Fallo persistente al guardar lote en Supabase (HTTP {resp.status_code}).")

    async def get_cycle_state(self, scraper_id: str, today_str: str) -> Tuple[Set[str], bool]:
        endpoint = f"{self.base_url}/rest/v1/scraper_state?scraper_id=eq.{scraper_id}&select=*"
        resp = await self.session.get(endpoint, headers=self.headers)
        if resp.status_code == 200:
            data = resp.json()
            if data and data[0].get("cycle_date") == today_str:
                row = data[0]
                return set(row.get("completed_paths") or []), bool(row.get("is_complete"))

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
        headers = {**self.headers, "Prefer": "resolution=merge-duplicates,return=minimal"}
        payload = {
            "scraper_id": scraper_id,
            "cycle_date": today_str,
            "completed_paths": sorted(completed_paths),
            "is_complete": is_complete,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        resp = await self.session.post(endpoint, headers=headers, json=payload)
        if resp.status_code not in (200, 201, 204):
            log.warning(f"No se pudo guardar scraper_state: HTTP {resp.status_code}")


class DiaonlineScraperEngine:
    def __init__(
        self,
        session: AsyncSession,
        db: SupabaseClient,
        scraper_name: str,
        proxy_url: Optional[str],
        semaphore: asyncio.Semaphore,
        max_concurrency: int,
        only_in_stock: bool,
        max_items: int,
        max_run_seconds: int,
    ) -> None:
        self.session = session
        self.db = db
        self.scraper_name = scraper_name
        self.proxy_url = proxy_url
        self.semaphore = semaphore
        self.max_concurrency = max_concurrency
        self.only_in_stock = only_in_stock
        self.max_items = max_items
        self.max_run_seconds = max_run_seconds
        self.start_monotonic = time.monotonic()

        self.seen_keys: Set[str] = set()
        self.new_count = 0
        self.updated_count = 0
        self.http_errors = 0
        self.push_lock = asyncio.Lock()

    @property
    def total_saved(self) -> int:
        return self.new_count + self.updated_count

    def time_budget_exceeded(self) -> bool:
        return self.max_run_seconds > 0 and (time.monotonic() - self.start_monotonic) >= self.max_run_seconds

    def limit_reached(self) -> bool:
        return (self.max_items > 0 and self.total_saved >= self.max_items) or self.time_budget_exceeded()

    async def request_json(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        retries: int = 4,
    ) -> Tuple[Any, Optional[int]]:
        request_url = build_encoded_url(f"{STORE_URL}{endpoint}", params)
        headers = build_headers(STORE_URL)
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
            batch_to_push: List[Dict[str, Any]] = []

            for raw in raw_products:
                parsed = parse_vtex_product(
                    raw,
                    store_url=STORE_URL,
                    query_context=query_context,
                    include_raw=False,
                )
                if not parsed:
                    continue
                if self.only_in_stock and not parsed["inStock"]:
                    continue

                dedup_key = parsed["productId"]
                if dedup_key in self.seen_keys:
                    continue

                self.seen_keys.add(dedup_key)
                batch_to_push.append(to_db_row(parsed))

                if self.max_items > 0 and (self.total_saved + len(batch_to_push)) >= self.max_items:
                    break

            if batch_to_push:
                existing_ids = await self.db.get_existing_product_ids(
                    [r["product_id"] for r in batch_to_push]
                )
                nuevos = sum(1 for r in batch_to_push if r["product_id"] not in existing_ids)
                actualizados = len(batch_to_push) - nuevos

                await self.db.upsert_products(batch_to_push)
                self.new_count += nuevos
                self.updated_count += actualizados

            return len(batch_to_push)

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
        cache_path = Path(__file__).with_name("categories_tree.json")
        if cache_path.exists():
            try:
                return json.loads(cache_path.read_text(encoding="utf-8"))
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

    async def run(self, mode: str, categories_filter: List[str]) -> None:
        dt_inicio = ahora_ar()
        today_ar = dt_inicio.strftime("%Y-%m-%d")
        scraper_id = f"diaonline_{mode}"

        completed_paths, is_complete = await self.db.get_cycle_state(scraper_id, today_ar)
        if is_complete:
            log.info(f"✅ Ciclo '{scraper_id}' para {today_ar} ya está completado. Saliendo.")
            return

        tree = await self.get_category_tree()
        if not tree:
            enviar_alerta(
                f"🚨 <b>ERROR CRÍTICO - {escapar_html(self.scraper_name)}</b>\n"
                f"🕒 {formato_hora(dt_inicio)}\n"
                f"❌ No se pudo descargar el árbol de categorías de Diaonline."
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

        pending = [leaf for leaf in leaves if leaf["path_ids"] not in completed_paths]
        ramas_procesadas_lote: List[str] = []

        # --- NOTIFICACIÓN DE INICIO ---
        enviar_alerta(
            f"🚀 <b>INICIO SCRAPER: {escapar_html(self.scraper_name)}</b>\n"
            f"⚙️ Modo: <code>{escapar_html(mode)}</code>\n"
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
            ramas_procesadas_lote.append(leaf["path_name"])
            await self.db.save_cycle_state(scraper_id, today_ar, completed_paths, False)

            await asyncio.sleep(random.uniform(0.5, 1.5))

        ciclo_terminado = len(completed_paths) >= len(leaves)
        if ciclo_terminado:
            await self.db.save_cycle_state(scraper_id, today_ar, completed_paths, True)

        dt_fin = ahora_ar()
        duracion = formato_duracion(time.monotonic() - self.start_monotonic)
        porcentaje = round((len(completed_paths) / len(leaves)) * 100, 1) if leaves else 100.0

        estado_texto = (
            "🎉 <b>¡CATÁLOGO DIARIO COMPLETADO AL 100%!</b>"
            if ciclo_terminado
            else f"⏳ <b>Lote pausado</b> (quedan {len(leaves) - len(completed_paths)} ramas para el próximo disparo)"
        )

        alerta_errores = (
            f"\n⚠️ Reintentos HTTP/Red en este lote: <b>{self.http_errors}</b>"
            if self.http_errors > 0
            else ""
        )

        # --- NOTIFICACIÓN DE FIN ---
        enviar_alerta(
            f"🏁 <b>FIN LOTE: {escapar_html(self.scraper_name)}</b>\n"
            f"🕒 Inicio: {formato_hora(dt_inicio)}\n"
            f"🕓 Fin: <b>{formato_hora(dt_fin)}</b> (Duración: <b>{duracion}</b>)\n\n"
            f"🆕 Registros nuevos: <b>{self.new_count}</b>\n"
            f"🔄 Registros actualizados: <b>{self.updated_count}</b>\n"
            f"📦 Total procesados en lote: <b>{self.total_saved}</b>\n"
            f"📂 Ramas extraídas ahora: <b>{len(ramas_procesadas_lote)}</b>\n"
            f"📊 Progreso hoy: <b>{len(completed_paths)}/{len(leaves)} ({porcentaje}%)</b>"
            f"{alerta_errores}\n\n"
            f"{estado_texto}"
        )


async def main() -> None:
    scraper_name = os.getenv("SCRAPER_NAME", "Diaonline Argentina")
    try:
        supabase_url = os.environ["SUPABASE_URL"]
        supabase_key = os.environ["SUPABASE_SERVICE_KEY"]
        proxy_url = os.getenv("PROXY_URL") or None

        mode = os.getenv("SCRAPER_MODE", "full_catalog")
        categories_raw = os.getenv("CATEGORIES", "")
        categories_filter = [c.strip() for c in categories_raw.split(",") if c.strip()]
        only_in_stock = os.getenv("ONLY_IN_STOCK", "true").lower() == "true"
        max_items = int(os.getenv("MAX_ITEMS") or "0")
        max_concurrency = max(1, min(int(os.getenv("MAX_CONCURRENCY") or "3"), 10))
        max_run_seconds = int(os.getenv("MAX_RUN_SECONDS") or "720")

        semaphore = asyncio.Semaphore(max_concurrency)

        async with (
            AsyncSession(impersonate="chrome", timeout=45) as scraper_session,
            AsyncSession(timeout=30) as db_session,
        ):
            db = SupabaseClient(session=db_session, url=supabase_url, key=supabase_key)
            engine = DiaonlineScraperEngine(
                session=scraper_session,
                db=db,
                scraper_name=scraper_name,
                proxy_url=proxy_url,
                semaphore=semaphore,
                max_concurrency=max_concurrency,
                only_in_stock=only_in_stock,
                max_items=max_items,
                max_run_seconds=max_run_seconds,
            )
            await engine.run(mode=mode, categories_filter=categories_filter)

    except Exception:
        err_trace = traceback.format_exc()[-600:]
        enviar_alerta(
            f"💥 <b>CAÍDA INESPERADA - {escapar_html(scraper_name)}</b>\n"
            f"🕒 {formato_hora(ahora_ar())}\n"
            f"<pre>{escapar_html(err_trace)}</pre>"
        )
        raise

if __name__ == "__main__":
    asyncio.run(main())