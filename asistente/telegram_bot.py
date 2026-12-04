"""Telegram para el asistente: mandar y recibir texto y notas de voz con el bot.

Solo librería estándar. Las funciones son "bloqueantes" (esperan la respuesta
de Telegram); desde asyncio se llaman con asyncio.to_thread.
"""
import http.client
import json
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

CONFIG = Path.home() / ".config" / "asistente"
PENDIENTES = CONFIG / "pendientes"   # lo que no se pudo mandar: sale cuando vuelve internet
ESPERAS = (2, 6)                     # segundos entre reintentos (3 intentos en total)


class SinConexion(RuntimeError):
    """No se pudo hablar con Telegram. El detalle técnico (como "Errno 104",
    que es "la conexión se cortó del otro lado") queda en .detalle, para el
    registro; el texto del error es para las personas."""

    def __init__(self, detalle):
        super().__init__("sin conexión con Telegram")
        self.detalle = detalle


def leer_env(archivo):
    """Lee líneas CLAVE=valor; ignora vacías y comentarios."""
    datos = {}
    if archivo.exists():
        for linea in archivo.read_text().splitlines():
            if "=" in linea and not linea.lstrip().startswith("#"):
                clave, valor = linea.split("=", 1)
                datos[clave.strip()] = valor.strip()
    return datos


def _token():
    return leer_env(CONFIG / "secretos.env")["TELEGRAM_TOKEN"]


def chat_familia():
    """El chat que recibe los avisos (emergencias, recordatorios, desconocidos)."""
    return leer_env(CONFIG / "ajustes.env")["TELEGRAM_CHAT_ID"]


def _pedir(metodo, cuerpo, tipo, espera=20, intentos=3):
    """Le pide algo a Telegram. En la casa de ella la conexión se corta sola
    varias veces por día ("Errno 104"): casi siempre alcanza con probar de
    nuevo a los segundos, así que se reintenta antes de dar el error."""
    url = f"https://api.telegram.org/bot{_token()}/{metodo}"
    for intento in range(intentos):
        pedido = urllib.request.Request(url, data=cuerpo, headers={"Content-Type": tipo})
        try:
            with urllib.request.urlopen(pedido, timeout=espera) as r:
                return json.load(r)["result"]
        except urllib.error.HTTPError as e:
            # Sin la URL: lleva el token adentro. 429 y 5xx son pasajeros; el resto, no.
            detalle = f"Telegram respondió {e.code} en {metodo}"
            if e.code != 429 and e.code < 500:
                raise RuntimeError(detalle) from None
        except urllib.error.URLError as e:
            detalle = f"{metodo}: {e.reason}"
        except (OSError, http.client.HTTPException) as e:   # cortes a mitad de la respuesta
            detalle = f"{metodo}: {e!r}"
        if intento < intentos - 1:
            time.sleep(ESPERAS[min(intento, len(ESPERAS) - 1)])
    raise SinConexion(detalle)


def mandar_texto(chat_id, texto):
    cuerpo = urllib.parse.urlencode({"chat_id": chat_id, "text": texto}).encode()
    return _pedir("sendMessage", cuerpo, "application/x-www-form-urlencoded")


def mandar_voz(chat_id, ogg, texto=None):
    """Manda un .ogg con Opus como nota de voz.

    Para subir un archivo, HTTP usa "multipart/form-data": el cuerpo va en
    partes separadas por una marca (boundary) que no aparece en los datos.
    """
    marca = uuid.uuid4().hex
    partes = [("chat_id", None, str(chat_id).encode())]
    if texto:
        partes.append(("caption", None, texto.encode()))
    partes.append(("voice", "aviso.ogg", Path(ogg).read_bytes()))
    cuerpo = bytearray()
    for nombre, archivo, datos in partes:
        cuerpo += f"--{marca}\r\n".encode()
        if archivo:
            cuerpo += (f'Content-Disposition: form-data; name="{nombre}"; filename="{archivo}"\r\n'
                       "Content-Type: audio/ogg\r\n\r\n").encode()
        else:
            cuerpo += f'Content-Disposition: form-data; name="{nombre}"\r\n\r\n'.encode()
        cuerpo += datos + b"\r\n"
    cuerpo += f"--{marca}--\r\n".encode()
    return _pedir("sendVoice", bytes(cuerpo), f"multipart/form-data; boundary={marca}", espera=60)


DESDE = CONFIG / "telegram-desde"   # el último mensaje ya procesado, por si se reinicia


def recibir(espera=30):
    """Espera mensajes nuevos ("long polling": Telegram contesta apenas llega
    algo, o a los `espera` segundos con la lista vacía) y los marca como leídos."""
    try:
        desde = int(DESDE.read_text())
    except (OSError, ValueError):
        desde = 0
    cuerpo = urllib.parse.urlencode({"offset": desde, "timeout": espera,
                                     "allowed_updates": '["message"]'}).encode()
    # Sin reintentos: quien llama ya vuelve a pedir enseguida.
    novedades = _pedir("getUpdates", cuerpo, "application/x-www-form-urlencoded",
                       espera=espera + 15, intentos=1)
    if novedades:
        DESDE.write_text(str(novedades[-1]["update_id"] + 1))
    return [u["message"] for u in novedades if "message" in u]


def descargar(file_id, destino):
    """Los archivos se piden en dos pasos: getFile da la ruta y después se baja."""
    cuerpo = urllib.parse.urlencode({"file_id": file_id}).encode()
    ruta = _pedir("getFile", cuerpo, "application/x-www-form-urlencoded")["file_path"]
    for intento in range(3):
        try:
            with urllib.request.urlopen(f"https://api.telegram.org/file/bot{_token()}/{ruta}", timeout=60) as r:
                Path(destino).write_bytes(r.read())
            return
        except (OSError, http.client.HTTPException) as e:   # URLError también es OSError
            detalle = f"bajar archivo: {getattr(e, 'reason', e)!r}"
            if intento < 2:
                time.sleep(ESPERAS[min(intento, len(ESPERAS) - 1)])
    raise SinConexion(detalle)


def mandar_o_guardar(chat_id, texto=None, ogg=None, de_ella=False):
    """Manda texto (o una nota de voz, con `texto` como leyenda). Si no hay
    conexión, lo guarda en PENDIENTES y devuelve False: reenviar_pendientes()
    lo manda cuando vuelva. Así nada de lo que dice ella se pierde."""
    try:
        if ogg:
            mandar_voz(chat_id, ogg, texto)
        else:
            mandar_texto(chat_id, texto)
        return True
    except SinConexion as e:
        print(f"(Telegram: {e.detalle}; queda guardado para mandarlo después)", flush=True)
    PENDIENTES.mkdir(mode=0o700, exist_ok=True)
    nombre = PENDIENTES / f"{time.time():.3f}"
    if ogg:
        shutil.copy(ogg, nombre.with_suffix(".ogg"))
    nombre.with_suffix(".json").write_text(json.dumps(
        {"chat": chat_id, "texto": texto, "ogg": bool(ogg), "de_ella": de_ella,
         "hora": time.strftime("%H:%M")}, ensure_ascii=False))
    nombre.with_suffix(".json").chmod(0o600)
    return False


def reenviar_pendientes():
    """Manda lo guardado, en orden. Devuelve cuántos de ella salieron (para
    contárselo). Si uno falla, para: ya se probará la próxima vez."""
    de_ella = 0
    for archivo in sorted(PENDIENTES.glob("*.json")) if PENDIENTES.exists() else []:
        datos = json.loads(archivo.read_text())
        ogg = archivo.with_suffix(".ogg")
        demora = f"(de las {datos['hora']}; recién ahora hubo conexión)"
        try:
            if datos["ogg"]:
                mandar_voz(datos["chat"], ogg, f"{datos['texto'] or ''} {demora}".strip())
            else:
                mandar_texto(datos["chat"], f"{datos['texto']}\n{demora}")
        except SinConexion:
            return de_ella
        archivo.unlink()
        ogg.unlink(missing_ok=True)
        de_ella += datos["de_ella"]
    return de_ella
