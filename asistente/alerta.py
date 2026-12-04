"""Etapa e: la emergencia (pulsación larga del botón).

1. El asistente pregunta "¿Es una emergencia?" y cuenta 10 segundos con las luces.
2. Un toque corto lo cancela. Si nadie lo cancela, AVISA: si se cayó y no
   puede contestar, el aviso tiene que salir igual.
3. Manda el aviso por Telegram y le ofrece mandar un mensaje: si toca el
   botón (dentro de un minuto) graba 10 segundos y los manda como nota de voz.
   Solo graba si ella toca: nunca queda escuchando de más.
4. Sin internet: lo dice y reintenta cada 20 segundos durante 5 minutos.

Las frases están grabadas en ~/asistente/frases/ (frases.py), así funcionan aunque
Gemini no responda.
"""
import asyncio
import collections
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

import telegram_bot
from luces import luz

FRASES = Path.home() / "asistente" / "frases"
PLACA = "plughw:seeed2micvoicec"
CUENTA = 10          # segundos para cancelar
GRABACION = 10       # segundos de audio que se mandan a la familia
ESPERA_MENSAJE = 60  # segundos para tocar el botón y grabar el mensaje
REINTENTO = 20       # segundos entre intentos sin internet
INTENTOS = 15        # 15 x 20 s = 5 minutos

activa = False       # los recordatorios esperan mientras haya una emergencia


async def _correr(*comando):
    p = await asyncio.create_subprocess_exec(
        *comando, stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
    try:
        await p.wait()
    finally:
        # Si cancelan la tarea (por ejemplo, una emergencia mientras suena un
        # mensaje), el proceso no puede quedar vivo con la placa de audio tomada.
        if p.returncode is None:
            p.kill()
            await p.wait()


def normalizar(wav, ganancia_max=20):
    """Sube el volumen de una grabación: los micrófonos graban bajito.

    Resta la continua (el promedio) y multiplica para que el pico quede al 90 %
    del máximo, sin pasar de `ganancia_max` veces (si no, el silencio con
    ruido de fondo se volvería un "shhh" fuerte). Con numpy: un minuto de audio
    se procesa en milisegundos (muestra por muestra en Python tardaba segundos).
    """
    with wave.open(str(wav)) as w:
        parametros = w.getparams()
        # Los primeros 0,2 s traen el salto del conversor al arrancar: afuera.
        w.readframes(w.getframerate() // 5)
        x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32)
    if x.size == 0:
        return
    x -= x.mean()
    # Un golpe aislado no debe frenar la ganancia: el "pico" es el valor que
    # supera al 99,9 % de las muestras, en lugar del máximo absoluto.
    pico = float(np.percentile(np.abs(x), 99.9)) or 1.0
    ganancia = min(ganancia_max, 0.9 * 32767 / pico)
    y = np.clip(x * ganancia, -32768, 32767).astype(np.int16)
    with wave.open(str(wav), "wb") as w:
        w.setparams(parametros)
        w.writeframes(y.tobytes())
    print(f"   (volumen x{ganancia:.1f})", flush=True)


async def grabar_hasta_silencio(wav, esperar=10, silencio=3, maximo=60, umbral=116, terminar=None):
    """Graba al micrófono hasta que la persona se calla, sin Gemini (sin tokens).

    Mide el volumen cada 0,1 s (sin la "continua"): si en `esperar` segundos no
    empezó a hablar, no graba nada y devuelve False; si habló, corta después de
    `silencio` segundos callada, a los `maximo`, o cuando se activa `terminar`
    (un asyncio.Event: el toque de "ya está"). Medido en el aparato: en
    silencio da ~80 y una voz normal ~1100; `umbral` es el mismo que usa la
    charla (580 con la señal x5), así entra también la voz bajita. Como en la
    charla, la voz tiene que oírse por encima del ruido de fondo (la tele).
    """
    tasa, bloque = 16000, 3200   # 100 ms de audio mono de 16 bits
    mic = await asyncio.create_subprocess_exec(
        "arecord", "-q", "-D", PLACA, "-t", "raw", "-f", "S16_LE", "-r", str(tasa), "-c", "1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
    audio, ultimos, hablo, callado = bytearray(), [], False, 0
    ruido = collections.deque(maxlen=30)   # volumen de los últimos 3 s: el más bajo es el fondo
    try:
        await mic.stdout.readexactly(tasa * 2 * 15 // 100)   # el salto del conversor al arrancar
        for n in range(maximo * 10):
            datos = await mic.stdout.readexactly(bloque)
            nivel = float(np.frombuffer(datos, dtype=np.int16).astype(np.float32).std())
            ruido.append(nivel)
            fuerte = nivel > max(umbral, 1.8 * min(ruido))
            audio += datos
            if hablo and terminar is not None and terminar.is_set():
                break
            if not hablo:
                ultimos = (ultimos + [fuerte])[-5:]
                hablo = sum(ultimos) >= 3           # 3 de los últimos 5 bloques con voz
                if not hablo and (n + 1) / 10 >= esperar:
                    return False
            else:
                callado = 0 if fuerte else callado + 1
                if callado >= silencio * 10:
                    break
    except asyncio.IncompleteReadError:
        pass
    finally:
        if mic.returncode is None:
            mic.kill()
        await mic.wait()
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(tasa)
        w.writeframes(bytes(audio))
    return hablo


async def decir(frase):
    await _correr("aplay", "-q", "-D", PLACA, str(FRASES / f"{frase}.wav"))


async def _esperar_toque(toques, segundos):
    try:
        return await asyncio.wait_for(toques.get(), timeout=segundos)
    except asyncio.TimeoutError:
        return None


async def _mandar(funcion, *args):
    """Intenta mandar a Telegram; sin conexión reintenta. Devuelve True si salió."""
    for intento in range(INTENTOS):
        try:
            await asyncio.to_thread(funcion, *args)
            return True
        except RuntimeError as e:
            print(f"   ✗ {e} (intento {intento + 1} de {INTENTOS})", flush=True)
            luz("error")
            if intento == 0:
                await decir("sin_internet")
            await asyncio.sleep(REINTENTO)
    return False


async def emergencia(toques):
    """Toda la secuencia. `toques` es la cola del botón, para poder cancelar."""
    global activa
    activa = True
    try:
        await _emergencia(toques)
    finally:
        activa = False


async def _emergencia(toques):
    apretado = time.strftime("%H:%M")
    print("🚨 Pulsación larga: preguntando si es una emergencia...", flush=True)
    while not toques.empty():  # toques viejos no cuentan como cancelación
        toques.get_nowait()

    luz("emergencia")
    await decir("pregunta")
    for quedan in range(CUENTA, 0, -1):
        luz("cuenta", quedan)
        toque = await _esperar_toque(toques, 1)
        if toque == "corto":
            print("   Cancelado con un toque.", flush=True)
            luz("esperando")
            await decir("cancelado")
            return
        if toque == "larga":
            break  # la volvió a mantener: es que sí, avisar ya

    luz("emergencia")
    print("   Avisando a la familia por Telegram...", flush=True)
    chat = telegram_bot.chat_familia()
    texto = (f"🚨 EMERGENCIA: tu abuela mantuvo apretado el botón de emergencia a las {apretado} "
             "y no canceló el aviso. Si graba un mensaje, te lo mando enseguida.")
    if not await _mandar(telegram_bot.mandar_texto, chat, texto):
        print("   ✗ No se pudo avisar en 5 minutos.", flush=True)
        luz("error")
        return
    print("   ✓ Aviso mandado. Esperando si quiere grabar un mensaje...", flush=True)
    luz("emergencia")
    await decir("avisado")

    while not toques.empty():
        toques.get_nowait()
    if await _esperar_toque(toques, ESPERA_MENSAJE) is None:
        print("   No grabó mensaje.", flush=True)
        await decir("tranquila")
        luz("esperando")
        return

    with tempfile.TemporaryDirectory() as tmp:
        wav, ogg = Path(tmp) / "mensaje.wav", Path(tmp) / "mensaje.ogg"
        luz("escuchando")
        print(f"   🎤 Grabando {GRABACION} s...", flush=True)
        # 16 kHz alcanza para voz y es 3 veces menos trabajo para normalizar.
        await _correr("arecord", "-q", "-D", PLACA, "-f", "S16_LE", "-r", "16000", "-c", "1",
                      "-d", str(GRABACION), str(wav))
        await asyncio.to_thread(normalizar, wav)
        await _correr("opusenc", "--quiet", str(wav), str(ogg))
        luz("emergencia")
        audio_ok = await _mandar(telegram_bot.mandar_voz, chat, ogg,
                                 f"🎤 Mensaje de tu abuela después del aviso ({apretado})")

    if audio_ok:
        print("   ✓ Mensaje mandado.", flush=True)
        await decir("mensaje_mandado")
        luz("esperando")
    else:
        print("   ✗ El mensaje de voz no salió.", flush=True)
        luz("error")
