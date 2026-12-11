import json
from pathlib import Path
from urllib.parse import urlparse

from curl_cffi import requests

STORE_URL = "https://diaonline.supermercadosdia.com.ar"
SCHEMA_PATH = Path(".actor/input_schema.json")
TREE_CACHE_PATH = Path(__file__).with_name("categories_tree.json")


def collect_categories(nodes, parent_names=None, seen_slugs=None):
    parent_names = parent_names or []
    seen_slugs = seen_slugs if seen_slugs is not None else set()
    entries = []

    for node in nodes:
        name = (node.get("name") or "").strip()
        raw_url = node.get("url") or ""
        slug = urlparse(raw_url).path.strip("/").lower()
        if not name or not slug:
            continue

        current_names = parent_names + [name]
        depth = len(current_names)

        if slug not in seen_slugs:
            seen_slugs.add(slug)
            label = f"📁 {name} (Toda la categoría)" if depth == 1 else " > ".join(current_names)
            entries.append((slug, label))

        children = node.get("children") or []
        if children and depth < 3:
            entries.extend(collect_categories(children, current_names, seen_slugs))

    return entries


def main():
    url = f"{STORE_URL}/api/catalog_system/pub/category/tree/3"
    print(f"Consultando árbol de categorías en {url} ...")
    resp = requests.get(
        url,
        impersonate="chrome",
        headers={
            "Accept": "application/json",
            "Accept-Language": "es-AR,es;q=0.9",
            "Referer": f"{STORE_URL}/",
        },
        timeout=30,
    )
    resp.raise_for_status()
    tree = resp.json()

    TREE_CACHE_PATH.write_text(json.dumps(tree, ensure_ascii=False), encoding="utf-8")

    entries = collect_categories(tree)
    if SCHEMA_PATH.exists():
        enums = [""] + [slug for slug, _ in entries]
        titles = ["-- Select a Diaonline category --"] + [label for _, label in entries]
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        schema["properties"]["category"]["enum"] = enums
        schema["properties"]["category"]["enumTitles"] = titles
        SCHEMA_PATH.write_text(json.dumps(schema, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"✅ Listo: {len(entries)} categorías guardadas en {TREE_CACHE_PATH}")


if __name__ == "__main__":
    main()