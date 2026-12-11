from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_PRICE_CONFIG: Dict[str, Any] = {
    "priceSource": "auto",
    "priceDivisor": 1.0,
    "listPriceSource": "auto",
    "listPriceDivisor": 1.0,
    "discountMode": "auto_from_prices",
    "maxListToPriceRatio": 3.0,
}


def load_price_config() -> Dict[str, Any]:
    cfg = dict(DEFAULT_PRICE_CONFIG)
    cfg_path = Path(__file__).with_name("price_config.json")
    if cfg_path.exists():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception:
            pass
    return cfg


def _get_vtex_key(obj: Any, *names: str) -> Any:
    """Lee claves VTEX tolerando Legacy (<Key>k__BackingField), PascalCase y camelCase."""
    if not isinstance(obj, dict):
        return None
    for name in names:
        if name in obj and obj[name] is not None:
            return obj[name]
        backing = f"<{name}>k__BackingField"
        if backing in obj and obj[backing] is not None:
            return obj[backing]
        low = name[0].lower() + name[1:] if name else name
        if low in obj and obj[low] is not None:
            return obj[low]
    return None


def _to_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    try:
        return float(str(val).strip().replace(",", "."))
    except (ValueError, TypeError):
        return None


def get_nested(data: Any, path: str, default: Any = None) -> Any:
    try:
        for part in path.split("."):
            if isinstance(data, list) and part.isdigit():
                data = data[int(part)]
            elif isinstance(data, dict):
                data = data.get(part)
            else:
                return default
            if data is None:
                return default
        return data
    except (IndexError, TypeError, AttributeError):
        return default


def parse_categories(product: Dict[str, Any]) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    categories = product.get("categories") or []
    if not categories:
        return None, None, None, None

    deepest = max(categories, key=lambda c: c.count("/"))
    parts = [p.strip() for p in deepest.strip("/").split("/") if p.strip()]
    clean_path = " > ".join(parts) if parts else None

    lvl1 = parts[0] if len(parts) > 0 else None
    lvl2 = parts[1] if len(parts) > 1 else None
    lvl3 = parts[2] if len(parts) > 2 else None
    return lvl1, lvl2, lvl3, clean_path


def extract_ean(items: List[Dict[str, Any]]) -> Optional[str]:
    for item in items:
        ean = item.get("ean")
        if ean and str(ean).strip():
            return str(ean).strip()
        for ref in item.get("referenceId") or []:
            if str(ref.get("Key", "")).upper() in ("EAN", "GTIN") and ref.get("Value"):
                return str(ref["Value"]).strip()
    return None


def parse_teasers_details(offer: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extrae todos los Teasers / PromotionTeasers con tipo de descuento, valor y cantidad mínima."""
    raw_list: List[Dict[str, Any]] = []
    for key in ("Teasers", "teasers", "PromotionTeasers", "promotionTeasers"):
        val = offer.get(key)
        if isinstance(val, list):
            raw_list.extend(x for x in val if isinstance(x, dict))

    parsed: List[Dict[str, Any]] = []
    seen = set()
    for t in raw_list:
        name = str(_get_vtex_key(t, "Name") or "").strip()
        conds = _get_vtex_key(t, "Conditions") or {}
        min_qty = int(_to_float(_get_vtex_key(conds, "MinimumQuantity")) or 0)
        effects = _get_vtex_key(t, "Effects") or {}
        params = _get_vtex_key(effects, "Parameters") or []

        eff_type = ""
        eff_val = 0.0
        if isinstance(params, list):
            for p in params:
                if not isinstance(p, dict):
                    continue
                pname = str(_get_vtex_key(p, "Name") or "").strip()
                pval = _to_float(_get_vtex_key(p, "Value"))
                if pname and pval is not None:
                    eff_type = pname
                    eff_val = pval
                    break

        sig = (name, eff_type, eff_val, min_qty)
        if sig in seen:
            continue
        seen.add(sig)
        parsed.append(
            {
                "name": name,
                "effectType": eff_type,
                "effectValue": eff_val,
                "minQuantity": min_qty,
            }
        )
    return parsed


def extract_promotions(offer: Dict[str, Any]) -> List[str]:
    promos: List[str] = []
    for t in parse_teasers_details(offer):
        if t["name"] and t["name"] not in promos:
            promos.append(t["name"])
    for key in ("DiscountHighLight", "discountHighlights"):
        for hl in offer.get(key) or []:
            if not isinstance(hl, dict):
                continue
            name = _get_vtex_key(hl, "Name")
            if name and str(name).strip() not in promos:
                promos.append(str(name).strip())
    return promos


def select_best_seller(sellers: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Elige el seller con stock y precio de góndola real."""
    if not sellers:
        return {}

    def seller_score(s: Dict[str, Any]) -> Tuple[int, int, int]:
        offer = s.get("commertialOffer") or {}
        qty = _to_float(offer.get("AvailableQuantity")) or 0
        price = _to_float(offer.get("Price")) or 0
        is_avail = bool(offer.get("IsAvailable"))
        has_stock = 1 if (is_avail or qty > 0) and price > 0 else 0
        valid_price = 1 if price >= 50 else 0
        is_default = 1 if s.get("sellerDefault") else 0
        return (has_stock, valid_price, is_default)

    return max(sellers, key=seller_score)


def extract_vtex_price_candidates(product: Dict[str, Any], offer: Dict[str, Any]) -> Dict[str, Any]:
    """Recopila todos los campos de precio oficiales de VTEX y descuentos por Teaser."""
    offer_price = _to_float(offer.get("Price"))
    offer_list = _to_float(offer.get("ListPrice"))
    offer_no_disc = _to_float(offer.get("PriceWithoutDiscount"))
    offer_full = _to_float(offer.get("FullSellingPrice"))
    offer_spot = _to_float(offer.get("spotPrice") or offer.get("SpotPrice"))

    # Mínimo en 1 pago desde Installments
    inst_1_vals: List[float] = []
    for inst in offer.get("Installments") or []:
        if not isinstance(inst, dict):
            continue
        if int(_to_float(inst.get("NumberOfInstallments")) or 0) == 1:
            v = _to_float(inst.get("Value")) or _to_float(inst.get("TotalValuePlusInterestRate"))
            if v and v > 0:
                inst_1_vals.append(v)
    inst_1_min = min(inst_1_vals) if inst_1_vals else None

    range_sell_low = _to_float(get_nested(product, "priceRange.sellingPrice.lowPrice"))
    range_sell_high = _to_float(get_nested(product, "priceRange.sellingPrice.highPrice"))
    range_list_high = _to_float(get_nested(product, "priceRange.listPrice.highPrice"))

    # Evaluar Teasers aplicables a 1 unidad (minQuantity <= 1)
    teasers = parse_teasers_details(offer)
    best_teaser_pct = 0.0
    best_teaser_price = offer_price
    applied_teaser_name = ""

    if offer_price and offer_price > 0:
        for t in teasers:
            if t["minQuantity"] > 1:
                continue
            etype = t["effectType"].lower()
            eval_num = t["effectValue"]
            cand_price = None
            cand_pct = 0.0

            if "percentualdiscount" in etype and 0 < eval_num < 95:
                cand_price = round(offer_price * (1.0 - eval_num / 100.0), 2)
                cand_pct = round(eval_num, 2)
            elif "nominaldiscount" in etype and 0 < eval_num < offer_price:
                cand_price = round(offer_price - eval_num, 2)
                cand_pct = round((eval_num / offer_price) * 100.0, 2)
            elif "maximumunitpricediscount" in etype and 0 < eval_num < offer_price:
                cand_price = round(eval_num, 2)
                cand_pct = round(((offer_price - eval_num) / offer_price) * 100.0, 2)

            if cand_price is not None and (best_teaser_price is None or cand_price < best_teaser_price):
                best_teaser_price = cand_price
                best_teaser_pct = cand_pct
                applied_teaser_name = t["name"]

    return {
        "commertialOffer.Price": offer_price,
        "commertialOffer.ListPrice": offer_list,
        "commertialOffer.PriceWithoutDiscount": offer_no_disc,
        "commertialOffer.FullSellingPrice": offer_full,
        "commertialOffer.spotPrice": offer_spot,
        "installments_1_min": inst_1_min,
        "priceRange.sellingPrice.lowPrice": range_sell_low,
        "priceRange.sellingPrice.highPrice": range_sell_high,
        "priceRange.listPrice.highPrice": range_list_high,
        "price_minus_teaser_discount": best_teaser_price,
        "teaser_percent": best_teaser_pct,
        "teaser_name": applied_teaser_name,
        "teasers_all": teasers,
    }


def resolve_vtex_prices(
    product: Dict[str, Any],
    offer: Dict[str, Any],
    store_url: str,
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[float], Optional[float], float]:
    """Resuelve (price, listPrice, discountPercent) según la configuración manual o automática."""
    cfg = dict(DEFAULT_PRICE_CONFIG)
    if config:
        cfg.update(config)

    cands = extract_vtex_price_candidates(product, offer)
    price_source = str(cfg.get("priceSource") or "auto")
    list_source = str(cfg.get("listPriceSource") or "auto")
    discount_mode = str(cfg.get("discountMode") or "auto_from_prices")
    p_div = float(cfg.get("priceDivisor") or 1.0)
    l_div = float(cfg.get("listPriceDivisor") or 1.0)
    max_ratio = float(cfg.get("maxListToPriceRatio") or 0.0)

    # 1. Resolver Precio Final (price)
    if price_source == "auto":
        price = cands["commertialOffer.Price"]
        range_sell = cands["priceRange.sellingPrice.highPrice"]
        if ".ar" in store_url.lower() and range_sell and range_sell >= 50:
            if price is None or price < 50:
                price = range_sell
    else:
        price = cands.get(price_source)
        if price is None or price <= 0:
            price = cands["commertialOffer.Price"]

    if price is None or price <= 0:
        return None, None, 0.0

    price = round(price / p_div, 2)

    # 2. Resolver Precio de Lista / Tachado (listPrice)
    if list_source == "same_as_price":
        list_price = price
    elif list_source == "auto":
        raw_list = cands["commertialOffer.ListPrice"]
        valid_cands: List[float] = []
        for k in (
            "commertialOffer.PriceWithoutDiscount",
            "commertialOffer.FullSellingPrice",
            "commertialOffer.Price",
            "priceRange.listPrice.highPrice",
        ):
            v = cands.get(k)
            if v and v >= price and (max_ratio <= 0 or v <= price * max_ratio):
                valid_cands.append(v)

        if raw_list and raw_list > 0:
            if raw_list >= price and (max_ratio <= 0 or raw_list <= price * max_ratio):
                valid_cands.append(raw_list)
            else:
                scaled_100 = round(raw_list / 100.0, 2)
                if scaled_100 >= price and (max_ratio <= 0 or scaled_100 <= price * max_ratio):
                    valid_cands.append(scaled_100)

        list_price = max(valid_cands) if valid_cands else price
    else:
        raw_selected_list = cands.get(list_source)
        if raw_selected_list and raw_selected_list > 0:
            list_price = round(raw_selected_list / l_div, 2)
        else:
            list_price = price

        if max_ratio > 0 and list_price > price * max_ratio:
            list_price = price
        if list_price < price:
            list_price = price

    # 3. Resolver Descuento (%)
    if discount_mode == "none":
        discount_pct = 0.0
    elif discount_mode == "teaser_percent":
        if cands["teaser_percent"] > 0:
            discount_pct = float(cands["teaser_percent"])
        elif list_price > price > 0:
            discount_pct = round(((list_price - price) / list_price) * 100.0, 2)
        else:
            discount_pct = 0.0
    else:
        discount_pct = round(((list_price - price) / list_price) * 100.0, 2) if list_price > price > 0 else 0.0

    return round(price, 2), round(list_price, 2), round(discount_pct, 2)


_PRICE_CONFIG = load_price_config()


def parse_vtex_product(
    product: Dict[str, Any],
    store_url: str,
    query_context: str = "",
    include_raw: bool = False,
) -> Optional[Dict[str, Any]]:
    product_id = product.get("productId")
    if not product_id:
        return None

    items = product.get("items") or []
    first_item = items[0] if items else {}
    sellers = first_item.get("sellers") or []

    selected_seller = select_best_seller(sellers)
    offer = selected_seller.get("commertialOffer") or {}

    price, list_price, discount_pct = resolve_vtex_prices(product, offer, store_url, _PRICE_CONFIG)
    available_qty = int(_to_float(offer.get("AvailableQuantity")) or 0)
    in_stock = bool((available_qty > 0 or offer.get("IsAvailable")) and (price is not None and price > 0))

    unit_multiplier = _to_float(first_item.get("unitMultiplier")) or 1.0
    measurement_unit = first_item.get("measurementUnit") or "un"
    price_per_unit = None
    if price and price > 0 and unit_multiplier > 0:
        price_per_unit = round(price / unit_multiplier, 2)

    lvl1, lvl2, lvl3, cat_path = parse_categories(product)

    raw_link = product.get("link") or ""
    if raw_link.startswith("http"):
        full_url = raw_link
    elif raw_link:
        full_url = f"{store_url}/{raw_link.lstrip('/')}"
    else:
        slug = product.get("linkText") or ""
        full_url = f"{store_url}/{slug}/p" if slug else store_url

    image_url = get_nested(first_item, "images.0.imageUrl")
    seller_id = str(selected_seller.get("sellerId") or "1")
    seller_name = selected_seller.get("sellerName")

    row: Dict[str, Any] = {
        "storeUrl": store_url,
        "productId": str(product_id),
        "skuId": str(first_item.get("itemId")) if first_item.get("itemId") else None,
        "ean": extract_ean(items),
        "referenceCode": product.get("productReference"),
        "name": first_item.get("nameComplete") or product.get("productName"),
        "brand": product.get("brand"),
        "price": price,
        "listPrice": list_price,
        "discountPercent": discount_pct,
        "pricePerUnit": price_per_unit,
        "measurementUnit": measurement_unit,
        "unitMultiplier": unit_multiplier,
        "inStock": in_stock,
        "availableQuantity": available_qty,
        "categoryLevel1": lvl1,
        "categoryLevel2": lvl2,
        "categoryLevel3": lvl3,
        "categoryPath": cat_path,
        "sellerName": seller_name,
        "isMarketplace": seller_id != "1",
        "promotions": extract_promotions(offer),
        "url": full_url,
        "image": image_url,
        "queryContext": query_context,
        "scrapedAt": datetime.now(timezone.utc).isoformat(),
    }

    if include_raw:
        row["rawJson"] = json.dumps(product, ensure_ascii=False)

    return row