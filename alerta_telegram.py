import html
import json
import os
import time
import urllib.error
import urllib.request


def escapar_html(texto: str) -> str:
    return html.escape(str(texto or ""))


def enviar_alerta(mensaje: str, max_reintentos: int = 3) -> bool:
    """Envía un mensaje HTML a Telegram con reintentos ante HTTP 429 o microcortes."""
    token = os.getenv("TELEGRAM_TOKEN", "").strip().strip('"').strip("'")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip().strip('"').strip("'")

    if not token or not chat_id:
        print("[TELEGRAM] Faltan TELEGRAM_TOKEN o TELEGRAM_CHAT_ID en el entorno.")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({
        "chat_id": chat_id,
        "text": mensaje,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }).encode("utf-8")

    for intento in range(1, max_reintentos + 1):
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status == 200:
                    return True
                print(f"[TELEGRAM ERROR] HTTP {resp.status} (intento {intento}/{max_reintentos})")
        except urllib.error.HTTPError as exc:
            detalle = exc.read().decode("utf-8", errors="ignore")
            print(f"[TELEGRAM HTTP {exc.code}] (intento {intento}/{max_reintentos}) {detalle}")
            if exc.code == 429:
                try:
                    wait = int(json.loads(detalle).get("parameters", {}).get("retry_after", 5)) + 1
                except Exception:
                    wait = 5 * intento
                time.sleep(min(wait, 30))
                continue
            if exc.code in (400, 401, 403, 404):
                return False
        except Exception as exc:
            print(f"[TELEGRAM EXCEPCIÓN] (intento {intento}/{max_reintentos}) {exc}")

        if intento < max_reintentos:
            time.sleep(2 * intento)

    return False