import json
import logging
import os
import signal
import sys
import time
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

URL = "https://agendamiento.dian.gov.co/"
MENSAJE_SIN_DISPONIBILIDAD = (
    "No se encontraron especialidades relacionadas "
    "según los filtros seleccionados."
)
INDICADORES_ERROR = [
    "ocurrió un error", "ha ocurrido un error", "intente nuevamente",
    "no fue posible", "error de conexión", "servicio no disponible",
]
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
INTERVALO = int(os.environ.get("CHECK_INTERVAL_SECONDS", "300"))
ARCHIVO_ESTADO = Path(__file__).with_name("state.json")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
logger = logging.getLogger("monitor-dian")
running = True


def detener(_signum, _frame):
    global running
    logger.info("Se recibió señal de apagado. Cerrando el monitor...")
    running = False


signal.signal(signal.SIGTERM, detener)
signal.signal(signal.SIGINT, detener)


def enviar_telegram(mensaje):
    endpoint = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    response = requests.post(
        endpoint, data={"chat_id": CHAT_ID, "text": mensaje}, timeout=20
    )
    response.raise_for_status()
    if not response.json().get("ok"):
        raise RuntimeError("Telegram no confirmó el envío del mensaje.")


def cargar_estado():
    try:
        contenido = json.loads(ARCHIVO_ESTADO.read_text(encoding="utf-8"))
        return contenido.get("last_state", "unknown")
    except FileNotFoundError:
        return "unknown"
    except (json.JSONDecodeError, OSError) as exc:
        raise RuntimeError(f"No se pudo leer state.json: {exc}") from exc


def guardar_estado(estado):
    ARCHIVO_ESTADO.write_text(
        json.dumps({"last_state": estado}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def revisar_portal():
    """Devuelve no_disponible, posible_cambio o error."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            page = browser.new_page()
            page.set_default_timeout(20000)
            logger.info("Abriendo portal DIAN...")
            page.goto(URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(3000)

            logger.info("Seleccionando Agendar cita...")
            page.locator("#control_209").click()
            page.wait_for_timeout(1500)
            logger.info("Seleccionando Persona Natural...")
            page.locator('#control_199 .btnTipoPersona[llave="1"]').click()
            page.wait_for_timeout(1500)
            logger.info("Seleccionando Videoatención...")
            page.locator('#control_200 .btnTipoAtencion[llave="2"]').click()
            page.wait_for_timeout(1500)
            logger.info("Seleccionando Devoluciones...")
            page.locator("#control_202 .btnCategoria").filter(
                has_text="Devoluciones"
            ).click()
            logger.info("Esperando respuesta del portal...")
            page.wait_for_timeout(8000)

            texto = page.locator("body").inner_text()
            texto_minusculas = texto.lower()
            mensaje_ausencia = page.get_by_text(
                MENSAJE_SIN_DISPONIBILIDAD, exact=True
            )

            if mensaje_ausencia.is_visible():
                logger.info("El portal muestra el mensaje habitual de ausencia.")
                return "no_disponible"

            if any(indicador in texto_minusculas for indicador in INDICADORES_ERROR):
                logger.warning("El portal mostró un posible mensaje de error.")
                return "error"

            if len(texto.strip()) < 100 or "devoluciones" not in texto_minusculas:
                logger.warning("La respuesta del portal no parece válida.")
                return "error"

            logger.warning("El mensaje habitual ya no aparece. Posible cambio.")
            return "posible_cambio"

        except Exception:
            logger.exception("No se pudo completar la revisión del portal.")
            return "error"
        finally:
            browser.close()


def revisar_una_vez():
    """Modo para GitHub Actions: realiza una revisión y termina."""
    if not BOT_TOKEN or not CHAT_ID:
        raise RuntimeError("Faltan los secretos BOT_TOKEN o CHAT_ID en GitHub.")

    estado_anterior = cargar_estado()
    estado_actual = revisar_portal()

    if estado_actual == "error":
        raise RuntimeError("La revisión falló; el estado anterior se conserva.")

    if estado_actual == "no_disponible":
        if estado_anterior != "no_disponible":
            guardar_estado("no_disponible")
            logger.info("Estado guardado: no_disponible.")
        else:
            logger.info("Sin cambios: continúa sin disponibilidad.")
        return

    if estado_actual == "posible_cambio":
        if estado_anterior == "posible_cambio":
            logger.info("El posible cambio ya fue notificado; no se repite la alerta.")
            return

        alerta = (
            "🔔 POSIBLE DISPONIBILIDAD DIAN\n\n"
            "El mensaje «No se encontraron especialidades relacionadas "
            "según los filtros seleccionados» ya no aparece después "
            "de seleccionar Devoluciones.\n\n"
            "Esto NO confirma que haya una cita disponible. Entra al "
            "portal DIAN y verifica manualmente si puedes continuar "
            "con tu trámite. El monitor no reserva citas ni diligencia "
            "datos personales."
        )
        enviar_telegram(alerta)
        guardar_estado("posible_cambio")
        logger.info("Alerta enviada y estado guardado.")


def main():
    if "--once" in sys.argv:
        revisar_una_vez()
        return

    if not BOT_TOKEN or not CHAT_ID:
        raise RuntimeError("Faltan BOT_TOKEN o CHAT_ID. Configúralos como variables de entorno.")
    if INTERVALO < 60:
        raise ValueError("CHECK_INTERVAL_SECONDS debe ser al menos 60.")

    ultimo_estado_valido = None
    logger.info("Monitor DIAN iniciado. Intervalo: %s segundos.", INTERVALO)

    while running:
        inicio = time.monotonic()
        estado = revisar_portal()

        if estado == "no_disponible":
            ultimo_estado_valido = "no_disponible"
        elif estado == "posible_cambio" and ultimo_estado_valido != "posible_cambio":
            alerta = (
                "🔔 POSIBLE DISPONIBILIDAD DIAN\n\n"
                "El mensaje «No se encontraron especialidades relacionadas "
                "según los filtros seleccionados» ya no aparece después "
                "de seleccionar Devoluciones.\n\n"
                "Esto NO confirma que haya una cita disponible. Entra al "
                "portal DIAN y verifica manualmente si puedes continuar "
                "con tu trámite. El monitor no reserva citas ni diligencia "
                "datos personales."
            )
            try:
                enviar_telegram(alerta)
                logger.info("Alerta de posible cambio enviada por Telegram.")
                ultimo_estado_valido = "posible_cambio"
            except Exception:
                logger.exception("Falló el envío de la alerta; se reintentará.")

        transcurrido = time.monotonic() - inicio
        espera = max(0, INTERVALO - transcurrido)
        if running and espera:
            logger.info("Próxima revisión en %.0f segundos.", espera)
            time.sleep(espera)

    logger.info("Monitor detenido.")


if __name__ == "__main__":
    main()
