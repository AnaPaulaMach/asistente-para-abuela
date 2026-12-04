"""El "buen día", la invitación de la tarde y el chequeo de que está bien.

- BUEN_DIA (hora en ajustes.env, por defecto 09:00): Beto la saluda con el
  clima del día (sin asustar con tormentas), quién cumple años y cuántos
  recordatorios tiene, y le pregunta algo fácil. Lo dice en una charla de
  Gemini, así ella puede contestarle hablando, sin tocar el botón.
- INVITACION (por defecto 17:00): una vez por día, si no charlaron en las
  últimas horas, Beto la invita a charlar con una sola pregunta. Si no
  contesta, no insiste. Con la radio sonando no interrumpe.
- CHEQUEO (por defecto 12:30): si desde la mañana no tocó el botón, no giró la
  ruedita ni le contestó a Beto, le avisa a la familia por Telegram. Un aviso
  por día como mucho. No le pide nada a ella: es una red de seguridad.
"""
import asyncio
import time

import clima
import personas
import recordatorios
import telegram_bot

DESDE = 6               # la "mañana" empieza a esta hora: lo de la noche anterior no cuenta
SIN_CHARLAR = 3 * 3600  # la invitación no va si charlaron en las últimas 3 horas


def _ajuste(clave, defecto):
    return telegram_bot.leer_env(telegram_bot.CONFIG / "ajustes.env").get(clave, defecto).strip()


def _clima_tranquilo():
    """El pronóstico en una frase calma: la lluvia y la tormenta se nombran suave."""
    try:
        d = clima.consultar()
        hoy = d["hoy"]
    except Exception:
        return ""
    cielo = hoy["cielo"]
    if "tormenta" in cielo or "fuerte" in cielo or "chaparrones" in cielo:
        cielo = "con algo de lluvia"
    return f"Hoy va a estar {cielo}, con una máxima de {hoy['maxima']} grados."


class Dia:
    def __init__(self, ocupado, radio, iniciar):
        self.ocupado = ocupado
        self.radio = radio
        self.iniciar = iniciar       # pone en la cola una charla que empieza Beto
        self.ultima_senal = 0.0      # la última vez que tocó, giró la ruedita o le habló
        self._hecho = {}             # "saludo"/"invitacion"/"chequeo" -> fecha en que se hizo

    def senal(self):
        """charla.py la llama con cada toque, cada giro de la ruedita y cuando ella habla."""
        self.ultima_senal = time.time()

    def _toca(self, que, hora):
        hoy = time.strftime("%d/%m")
        if self._hecho.get(que) == hoy or time.strftime("%H:%M") < hora:
            return False
        # Solo en los primeros 30 minutos: si la Pi se prende a la tarde, no saluda "buen día".
        h, m = (int(x) for x in hora.split(":"))
        if time.time() - time.mktime(time.localtime()[:3] + (h, m, 0, 0, 0, -1)) > 1800:
            self._hecho[que] = hoy
            return False
        return True

    async def bucle(self):
        while True:
            try:
                for que, hora, accion in (("saludo", _ajuste("BUEN_DIA", "09:00"), self.saludar),
                                          ("invitacion", _ajuste("INVITACION", "17:00"), self.invitar),
                                          ("chequeo", _ajuste("CHEQUEO", "12:30"), self.chequear)):
                    if self._toca(que, hora) and not self.ocupado():
                        self._hecho[que] = time.strftime("%d/%m")
                        await accion()
            except Exception as e:
                print(f"(día: {e})", flush=True)
            await asyncio.sleep(20)

    async def saludar(self):
        datos = [await asyncio.to_thread(_clima_tranquilo)]
        cumplen = personas.cumplen_hoy()
        if cumplen:
            datos.append(f"Hoy cumple años {' y '.join(cumplen)}.")
        cuantos = len(recordatorios.leer())
        if cuantos:
            datos.append("Hoy tiene un recordatorio." if cuantos == 1 else f"Hoy tiene {cuantos} recordatorios.")
        self.iniciar(
            "(Es la mañana y todavía no hablaron. Saludala vos con el buen día, cortito y "
            "cálido, contale esto en tus palabras: " + " ".join(d for d in datos if d) +
            " Terminá con una sola pregunta fácil, por ejemplo cómo durmió o cómo amaneció.)")

    async def invitar(self, forzar=False):
        """forzar: para probarla desde el panel, aunque hayan charlado hace poco."""
        if not forzar and time.time() - self.ultima_senal < SIN_CHARLAR:
            return   # ya charlaron hace poco
        self.iniciar(
            "(Es la tarde y hace rato que no charlan. Invitala vos a charlar con una sola "
            "pregunta corta y cálida sobre algo que le guste: contarle algo de un santo, "
            "una receta, un recuerdo. Si no contesta, no insistas.)")

    async def chequear(self):
        manana = time.mktime(time.localtime()[:3] + (DESDE, 0, 0, 0, 0, -1))
        if self.ultima_senal >= manana:
            return
        ella = personas.cargar().get("ella", {})
        nombre = ella.get("apodo") or ella.get("nombre") or "Tu abuela"
        telefono = f" Su teléfono: {ella['telefono']}." if ella.get("telefono") else ""
        print("☀️  Chequeo: no hubo señales esta mañana, aviso a la familia", flush=True)
        await asyncio.to_thread(
            telegram_bot.mandar_o_guardar, telegram_bot.chat_familia(),
            f"☀️ {nombre} todavía no habló con el asistente hoy ({time.strftime('%H:%M')}): "
            f"no tocó el botón, no giró el volumen ni le contestó hablando desde la mañana. "
            f"¿La llamás?{telefono}")
