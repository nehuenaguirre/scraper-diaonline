import html
import json
import os
import urllib.error
import urllib.request


def escapar_html(texto: str) -> str:
    return html.escape(str(texto or ""))


def enviar_alerta(mensaje: str) -> None:
    """Envía un mensaje HTML a Telegram leyendo credenciales desde variables de entorno."""
    token = os.getenv("TELEGRAM_TOKEN", "").strip().strip('"').strip("'")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip().strip('"').strip("'")

    if not token or not chat_id:
        print("[TELEGRAM] Faltan TELEGRAM_TOKEN o TELEGRAM_CHAT_ID en el entorno.")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({
        "chat_id": chat_id,
        "text": mensaje,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                print(f"[TELEGRAM ERROR] HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        detalle = exc.read().decode("utf-8", errors="ignore")
        print(f"[TELEGRAM HTTP {exc.code}] {detalle}")
    except Exception as exc:
        print(f"[TELEGRAM EXCEPCIÓN] {exc}")