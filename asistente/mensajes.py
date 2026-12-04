"""Mensajes de la familia por Telegram, dichos en voz alta, y respuestas de ella.

- Alguien de la familia le escribe o le manda un audio al bot: el asistente
  se lo dice a ella ("Te llegó un mensaje de tu nieta. Dice: ...") y le
  confirma al que lo mandó que ya se lo dijo.
- Solo la familia: los chats anotados en personas.toml, o quien tenga su
  usuario de Telegram anotado ahí (la primera vez se guarda su chat). A
  cualquier otro se lo ignora, y a la familia le llega un aviso.
- Ella contesta hablando ("decile a mi hija que gracias"): la herramienta
  mandar_mensaje de charla.py usa mandar().
- Los mensajes del día quedan anotados para el prompt: "¿qué me dijo?".
"""
import asyncio
import hashlib
import json
import tempfile
import time
import wave
from pathlib import Path

import alerta
import tareas
import frases
import personas
import telegram_bot
from llamadas import _buscar
from luces import luz

CASA = Path.home() / "asistente"
VOCES = CASA / "frases" / "mensajes"            # avisos grabados ("Te llegó un audio de ...")
RECIENTES = telegram_bot.CONFIG / "mensajes-recientes.json"
LARGO_MAX = 600                                   # caracteres: un mensaje más largo se corta
VIEJO = 10                                        # minutos: un mensaje más viejo no se dice
ESPERA_RESPUESTA = 15                             # segundos para tocar el botón y contestar
PAUSA_RESPUESTA = 6                               # segundos callada que dan su respuesta por terminada
ESPERA_AGREGAR = 6                                # después de "¿terminaste?", para tocar y seguir
PARTES_MAX = 4                                    # veces que puede agregar algo a una respuesta
REINTENTOS_ENTREGA = 3                            # veces que se prueba decirle un mensaje


def _ella():
    e = personas.cargar().get("ella", {})
    return e.get("apodo") or e.get("nombre") or "tu abuela"


def _nombre(p):
    return p.get("apodo") or p["nombre"]


def recientes(horas=24):
    """Los mensajes de las últimas `horas`, para el prompt."""
    try:
        lista = json.loads(RECIENTES.read_text())
    except (OSError, ValueError):
        return []
    return [m for m in lista if time.time() - m["cuando"] < horas * 3600]


def _anotar(de, texto):
    lista = recientes() + [{"cuando": time.time(), "hora": time.strftime("%H:%M"), "de": de, "texto": texto}]
    RECIENTES.write_text(json.dumps(lista[-20:], ensure_ascii=False))
    RECIENTES.chmod(0o600)


def mandar(persona, texto):
    """Lo que ella le dice a alguien. Le llega a esa persona si el bot conoce su
    chat; si no, a la familia, aclarando para quién es."""
    texto = texto.strip()
    if not texto:
        return {"error": "no hay nada para mandar"}
    elegida = _buscar(persona, personas.cargar())
    if elegida and elegida.get("telegram"):
        salio = telegram_bot.mandar_o_guardar(elegida["telegram"], f"💬 {_ella()} dice: {texto}", de_ella=True)
        return _resultado(salio, {"ok": True, "mandado_a": _nombre(elegida)})
    para = _nombre(elegida) if elegida else persona.strip()
    salio = telegram_bot.mandar_o_guardar(
        telegram_bot.chat_familia(), f"💬 {_ella()} le manda a {para or 'la familia'}: {texto}"
        + (f"\n({para} no tiene Telegram con el asistente: ¿se lo pasás?)" if para else ""), de_ella=True)
    return _resultado(salio, {"ok": True, "mandado_a": "la familia",
                              "nota": f"{para} no tiene Telegram: se lo mandé a la familia" if para else ""})


def _resultado(salio, resultado):
    """Si no salió, quedó guardado: que Gemini se lo diga con calma, sin errores."""
    if not salio:
        resultado["nota"] = ("ahora no hay internet: quedó guardado y sale solo apenas vuelva. "
                             "Decíselo con calma, sin hablar de errores")
    return resultado


class Mensajes:
    def __init__(self, cliente, ocupado, radio, vigilante=None):
        self.cliente = cliente
        self.vigilante = vigilante    # se entera de si hay internet (por si hay que avisar)
        self.ocupado = ocupado        # función: ¿hay charla, emergencia o recordatorio en curso?
        self.radio = radio
        self.entregando = False
        self.esperando_toque = False  # preguntó "¿querés contestarle?" y espera un toque
        self._toque = None
        self._cancelado = False
        self._toque_antes = False     # tocó mientras le leía el mensaje: quiere contestar
        self._entrega = None          # la tarea del mensaje en curso (cancelable)
        self._fin_grabacion = None    # mientras graba su respuesta: un toque la termina
        self.cola = asyncio.Queue()
        self._desconocidos = {}       # chat -> cuándo se avisó (un aviso por hora)

    async def escuchar(self):
        """Espera mensajes de Telegram todo el tiempo y los pone en la cola."""
        tareas.lanzar(self._entregar_en_orden(), "entregar mensajes")
        while True:
            try:
                nuevos = await asyncio.to_thread(telegram_bot.recibir, 30)
                if self.vigilante:
                    await asyncio.to_thread(self.vigilante.conexion, True)
                for m in nuevos:
                    await self._recibido(m)
                # Hay conexión: sale lo que había quedado guardado.
                if await asyncio.to_thread(telegram_bot.reenviar_pendientes) and not self.ocupado():
                    await alerta.decir("pendiente_mandado")
            except Exception as e:  # sin internet, etc.: reintenta en un rato
                print(f"(mensajes: {getattr(e, 'detalle', e)})", flush=True)
                if self.vigilante:
                    self.vigilante.conexion(False)
                await asyncio.sleep(20)

    async def _recibido(self, m):
        chat = m.get("chat", {})
        de = m.get("from", {})
        persona = await asyncio.to_thread(personas.de_telegram, chat.get("id"), de.get("username"))
        if persona is None:
            await self._desconocido(chat, de)
            return
        nombre = _nombre(persona)
        if time.time() - m.get("date", time.time()) > VIEJO * 60:
            # Llegó mientras el aparato estaba apagado o sin internet: no lo dice de golpe.
            await asyncio.to_thread(telegram_bot.mandar_o_guardar, chat["id"],
                                    f"Recién lo veo (el aparato estuvo sin conexión). Si todavía querés, mandámelo de nuevo.")
            return
        if m.get("text", "").startswith("/"):
            # /start: lo manda Telegram la primera vez que alguien abre el bot.
            await asyncio.to_thread(telegram_bot.mandar_o_guardar, chat["id"],
                                    f"Hola, {nombre}: lo que me mandes (texto o audio) se lo digo a {_ella()}.")
            return
        audio = m.get("voice") or m.get("audio")
        if audio:
            self.cola.put_nowait({"chat": chat["id"], "de": nombre, "audio": audio["file_id"]})
        elif m.get("text"):
            self.cola.put_nowait({"chat": chat["id"], "de": nombre, "texto": m["text"][:LARGO_MAX]})
        else:
            await asyncio.to_thread(telegram_bot.mandar_o_guardar, chat["id"],
                                    "Solo puedo pasarle textos y audios.")
        print(f"✉️  Mensaje de {nombre}", flush=True)

    async def _desconocido(self, chat, de):
        quien = " ".join(x for x in (de.get("first_name"), de.get("last_name")) if x) or "alguien"
        usuario = f" (@{de['username']})" if de.get("username") else ""
        print(f"(mensaje de un desconocido: {quien}{usuario}, ignorado)", flush=True)
        if time.time() - self._desconocidos.get(chat.get("id"), 0) < 3600:
            return
        self._desconocidos[chat.get("id")] = time.time()
        try:
            await asyncio.to_thread(
                telegram_bot.mandar_texto, telegram_bot.chat_familia(),
                f"👤 {quien}{usuario} le escribió al asistente y no está en la lista: no se lo pasé a {_ella()}. "
                "Si es de la familia, anotá su usuario de Telegram en su ficha (telegram_usuario).")
        except RuntimeError:
            pass

    async def _voz(self, texto, guardar=False):
        """El texto dicho con la voz del asistente (Gemini). Los avisos fijos
        ("Te llegó un audio de ...") se guardan para no pedirlos cada vez."""
        nombre = hashlib.sha1(f"{frases.VOZ}|{texto}".encode()).hexdigest()[:12] + ".wav"
        destino = (VOCES if guardar else Path(tempfile.gettempdir())) / nombre
        if not destino.exists():
            destino.parent.mkdir(parents=True, exist_ok=True)
            await frases.grabar(self.cliente, texto, destino)
        return destino

    async def _tocar(self, wav):
        await alerta._correr("aplay", "-q", "-D", alerta.PLACA, str(wav))

    async def _entregar_en_orden(self):
        while True:
            m = await self.cola.get()
            try:
                while self.ocupado():      # espera que termine la charla, la emergencia o un recordatorio
                    await asyncio.sleep(2)
                await self._una_entrega(m)
            except Exception as e:  # nunca dejar de atender los mensajes que siguen
                print(f"(mensajes: error inesperado: {e!r})", flush=True)

    def cancelar(self):
        """Corta en seco lo que se esté diciendo o grabando (la emergencia manda)."""
        self._cancelado = True
        if self._entrega and not self._entrega.done():
            self._entrega.cancel()

    async def _una_entrega(self, m):
        self.entregando = True
        self._cancelado, self._toque_antes = False, False
        pausada = self.radio.parar() if self.radio and self.radio.sonando() else None
        luz("mensaje")
        try:
            # Una tarea aparte, para poder cancelarla con cancelar() sin
            # frenar el bucle que espera los mensajes que siguen.
            self._entrega = tareas.lanzar(self._entregar_y_ofrecer(m), "mensaje")
            await self._entrega
        except asyncio.CancelledError:
            print("  (mensaje cortado por una emergencia)", flush=True)
        except Exception as e:
            print(f"(no pude decir el mensaje de {m['de']}: {getattr(e, 'detalle', e)})", flush=True)
            m["intentos"] = m.get("intentos", 1) + 1
            if m["intentos"] <= REINTENTOS_ENTREGA:
                # Casi siempre es un corte de internet de un momento: se vuelve a probar.
                if m["intentos"] == 2:
                    self._avisar(m["chat"], f"Se cortó internet un momento y todavía no se lo pude "
                                            f"decir a {_ella()}. Lo vuelvo a intentar en un minuto.")
                tareas.lanzar(self._reencolar(m, 60), "reintentar mensaje")
            else:
                self._avisar(m["chat"], f"No pude decírselo a {_ella()}: el aparato no tiene buena "
                                        "conexión. Probá mandarlo de nuevo más tarde.")
        finally:
            self.entregando, self._entrega = False, None
            if pausada and not self._cancelado:
                self.radio.tocar(pausada)
            elif not self._cancelado:
                luz("esperando")

    async def _reencolar(self, m, segundos):
        await asyncio.sleep(segundos)
        self.cola.put_nowait(m)

    def _avisar(self, chat, texto):
        """Un aviso a quien mandó el mensaje, de fondo y sin perderse."""
        tareas.lanzar(asyncio.to_thread(telegram_bot.mandar_o_guardar, chat, texto), "aviso")

    async def _entregar_y_ofrecer(self, m):
        await self._entregar(m)
        self._confirmar(m["chat"], f"✓ Se lo dije a {_ella()} ({time.strftime('%H:%M')}).")
        if not self._cancelado:
            await self._ofrecer_respuesta(m)

    def atender_toque(self, toque):
        """charla.py lo llama con cada toque. Mientras se está diciendo un mensaje,
        un toque corto es "quiero contestar" (aunque llegue antes de la pregunta)
        y se queda acá: devuelve True. Mantenerlo apretado cancela la respuesta y
        sigue a la emergencia: devuelve False."""
        if not self.entregando:
            return False
        if toque == "larga":
            self.cancelar()   # la emergencia no espera: se corta el mensaje ya
            return False
        if self._fin_grabacion is not None:
            self._fin_grabacion.set()   # grabando su respuesta: el toque es "ya está"
            return True
        if self.esperando_toque and self._toque:
            self._toque.set()
        else:
            self._toque_antes = True
        return True

    async def _ofrecer_respuesta(self, m):
        """'¿Querés contestarle?': si toca el botón, la graba hasta que se calla y
        se la manda como nota de voz. Todo con frases grabadas y en la Pi: sin tokens."""
        if self._cancelado:
            return  # la mantuvo apretada: es la emergencia, no una respuesta
        # La espera del toque empieza ANTES de la pregunta: si toca mientras Beto
        # habla ("tocá el botón..."), también cuenta.
        self._toque = asyncio.Event()
        if self._toque_antes or self._cancelado:
            self._toque.set()
        self.esperando_toque = True
        luz("mensaje")
        if not self._toque.is_set():
            await alerta.decir("pregunta_responder")
        else:
            await alerta.decir("te_escucho")  # ya había tocado: que sepa cuándo hablar
        print("  (¿contesta? esperando un toque)", flush=True)
        try:
            await asyncio.wait_for(self._toque.wait(), timeout=ESPERA_RESPUESTA)
        except asyncio.TimeoutError:
            print("  (no quiso contestar)", flush=True)
            return
        finally:
            self.esperando_toque = False
            self._toque, self._toque_antes = None, False
        if self._cancelado:
            return
        with tempfile.TemporaryDirectory() as tmp:
            wav, ogg = Path(tmp) / "respuesta.wav", Path(tmp) / "respuesta.ogg"
            if not await self._grabar_respuesta(Path(tmp), wav):
                print("  (no la escuché hablar)", flush=True)
                await alerta.decir("respuesta_sin_voz")
                return
            await asyncio.to_thread(alerta.normalizar, wav)
            await alerta._correr("opusenc", "--quiet", str(wav), str(ogg))
            luz("pensando")
            salio = await asyncio.to_thread(telegram_bot.mandar_o_guardar, m["chat"],
                                            f"🎤 Respuesta de {_ella()}", ogg, True)
        await alerta.decir("respuesta_mandada" if salio else "respuesta_pendiente")
        print(f"🎤 {_ella()} le contestó a {m['de']}" + ("" if salio else " (guardada: sin conexión)"), flush=True)

    async def _grabar_respuesta(self, carpeta, wav):
        """Graba su respuesta. Ella hace pausas largas: se corta recién con
        PAUSA_RESPUESTA segundos callada (o con un toque), y antes de mandar le
        pregunta "¿Terminaste?": si toca, graba otra parte y la suma al final."""
        partes = []
        for n in range(PARTES_MAX):
            parte = carpeta / f"parte{n}.wav"
            self._fin_grabacion = asyncio.Event()
            luz("escuchando")
            print("  🎤 grabando la respuesta…", flush=True)
            try:
                hablo = await alerta.grabar_hasta_silencio(parte, silencio=PAUSA_RESPUESTA,
                                                           terminar=self._fin_grabacion)
            finally:
                self._fin_grabacion = None
            if hablo:
                partes.append(parte)
            if not partes or self._cancelado or n == PARTES_MAX - 1:
                break
            luz("mensaje")
            self._toque, self.esperando_toque = asyncio.Event(), True
            await alerta.decir("agregar_algo")
            try:
                await asyncio.wait_for(self._toque.wait(), timeout=ESPERA_AGREGAR)
            except asyncio.TimeoutError:
                break   # no tocó: terminó
            finally:
                self._toque, self.esperando_toque = None, False
            await alerta.decir("te_escucho")
        if not partes:
            return False
        with wave.open(str(wav), "wb") as salida:   # las partes, una atrás de la otra
            for i, parte in enumerate(partes):
                with wave.open(str(parte)) as entrada:
                    if i == 0:
                        salida.setparams(entrada.getparams())
                    salida.writeframes(entrada.readframes(entrada.getnframes()))
        return True

    async def _entregar(self, m):
        # Lo lento (que Gemini prepare la voz del mensaje, o bajar el audio) arranca
        # en paralelo, ANTES de anunciar: mientras suena "Te llegó un mensaje de…",
        # el mensaje ya se está preparando, y casi no queda silencio en el medio.
        t0 = time.monotonic()
        if "texto" in m:
            # En dos partes: si va todo junto ("... Dice: Hola"), Gemini lee
            # solo el mensaje y se saltea quién lo manda. La voz del mensaje se
            # va guardando en una cola mientras suena el anuncio, y después se
            # reproduce a medida que llega (no queda en ningún archivo).
            pedazos = asyncio.Queue()

            async def generar():
                try:
                    async for pedazo in frases.voz_en_partes(self.cliente, m["texto"]):
                        pedazos.put_nowait(pedazo)
                finally:
                    pedazos.put_nowait(None)

            generando = tareas.lanzar(generar(), "voz del mensaje")
            parlante = None
            try:
                await self._tocar(await self._voz(f"Te llegó un mensaje de {m['de']}.", guardar=True))
                parlante = await asyncio.create_subprocess_exec(
                    "aplay", "-q", "-D", alerta.PLACA, "-t", "raw", "-f", "S16_LE", "-r", "24000", "-c", "1",
                    stdin=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
                primero = True
                while (pedazo := await pedazos.get()) is not None:
                    if primero:
                        print(f"  (el mensaje empezó a sonar a los {time.monotonic() - t0:.1f} s)", flush=True)
                        primero = False
                    parlante.stdin.write(pedazo)
                    await parlante.stdin.drain()
                parlante.stdin.close()
                await parlante.wait()
                await generando  # si Gemini falló, que se entere quien lo mandó
            finally:
                # Si se cortó (emergencia o error), no queda nada vivo usando la placa.
                generando.cancel()
                if parlante and parlante.returncode is None:
                    parlante.kill()
                    await parlante.wait()
            _anotar(m["de"], m["texto"])
            return
        with tempfile.TemporaryDirectory() as tmp:
            ogg, wav = Path(tmp) / "audio.ogg", Path(tmp) / "audio.wav"

            async def preparar():
                await asyncio.to_thread(telegram_bot.descargar, m["audio"], ogg)
                await alerta._correr("opusdec", "--quiet", "--rate", "48000", str(ogg), str(wav))

            listo = tareas.lanzar(preparar(), "bajar audio")
            try:
                await self._tocar(await self._voz(f"Te llegó un audio de {m['de']}.", guardar=True))
                await listo
            finally:
                listo.cancel()
            print(f"  (audio listo a los {time.monotonic() - t0:.1f} s)", flush=True)
            await self._tocar(wav)
        _anotar(m["de"], "(un audio)")

    def _confirmar(self, chat, texto):
        """Manda la confirmación de fondo: que no haga esperar a la pregunta."""
        tareas.lanzar(asyncio.to_thread(telegram_bot.mandar_o_guardar, chat, texto), "confirmación")
