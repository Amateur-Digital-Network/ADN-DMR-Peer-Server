# Voz, anuncios y TTS

> **Los anuncios programados y el TTS son un plugin** — `plugins/voice-announcements/`, activado por defecto. Los anuncios siguen en `adn-voice.yaml` por retrocompatibilidad. Para desactivar el plugin o cambiar sus tiempos, copia su `config.example.yaml` a `config.yaml` (ignorado por git); sin ese archivo funciona con los valores por defecto. La configuración no cambia (este fichero); el plugin la sigue cada 15 s y el servidor le autoriza exactamente los TGs e IDs DMR que usan sus ítems (se puede ajustar con `PLUGINS.send.voice-announcements`, ver [Plugins](plugins.md#envío-de-datos-y-voz-de-grupo-opcional)). El ident de voz, los 999x a demanda y el aviso de desconexión siguen en el núcleo.

## Ficheros de configuración

- **`adn-voice.yaml`** (opcional, no versionada) — fusionada en `config["VOICE"]`.
- Recarga en caliente por **mtime** del fichero (~bucle de 15 s).

Plantilla: `adn-voice.example.yaml`.

## Identidad de voz del servidor (`DMR_ID` configurable)

Toda la voz **originada por el servidor** usa un **DMR ID** configurable en `adn-voice.yaml`:

```yaml
VOICE:
  DMR_ID: 1000001        # opcional; predeterminado 1000001

  TTS_ANNOUNCEMENTS:
    - ENABLED: true
      FILE: texto1
      TG: 730500
      DMR_ID: 3109898    # opcional; hereda VOICE.DMR_ID si se omite
```

- **`VOICE.DMR_ID`** — ID RF predeterminado. **Opcional** — sin cambios en `adn-voice.yaml` existente.
- **`DMR_ID` por ítem** — override en cada fila de `ANNOUNCEMENTS` / `TTS_ANNOUNCEMENTS`. También opcional.
- **Callsign** — lo resuelve la base de suscriptores (`users` / `SUB_MAP`) para ese DMR ID; no va en voice config.

Aplica a:

- **ANNOUNCEMENTS** y **TTS_ANNOUNCEMENTS** programados (destino = el campo **`TG`** de cada ítem).
- Clips **bajo demanda** disparados marcando **9991–9999** (sólo lo oye el hotspot que lo pidió, en **TG 9** y el slot desde el que llamó; sigues marcando **999x** para solicitar el fichero).
- Líneas de voz de **desconectado / reflector** (igual: **TG 9** / **TS2**).

Ver [TG 9 — carril de servicio local](special-numbers.md#tg-9-local-service-lane-prompts-and-bridge-plumbing) por qué se usa TG 9 y qué debe estar habilitado en el hotspot.

- **Ident por voz** (destino **all-call** o **`OVERRIDE_IDENT_TG`**).

Ver [Números especiales — ID de voz del servidor](special-numbers.md#server-voice-source-id-configurable) para la tabla completa.

## Funciones

| Función | Descripción |
|---------|-------------|
| **Anuncios programados** | Frases AMBE desde `Audio/<lang>/ondemand/` según horario / intervalo. |
| **Anuncios TTS** | Texto → gTTS → MP3 → ffmpeg → WAV → vocoder → AMBE (ver tubería abajo). |
| **Ident por voz** | Identificación cada hora (opcional); `VOICE_IDENT` en la config principal del servidor, `OVERRIDE_IDENT_TG` / all-call. En un MASTER compartido, por cada hotspot que lo pide con `VOICE=1` en sus OPTIONS (ver [Configuración](configuration.md)). |
| **Grabación** | Si está habilitada, graba AMBE a disco para tráfico en **`RECORDING_TG`** / **`RECORDING_TIMESLOT`** (ver plantilla `adn-voice.example.yaml`). |
| **Bajo demanda (9991–9999)** | Ver [Números especiales](special-numbers.md). |

## Tubería TTS (resumen)

1. Texto fuente en `.txt` bajo `Audio/<idioma>/ondemand/`.
2. **gTTS** produce **MP3**.
3. **ffmpeg** convierte a **WAV**.
4. Comando vocoder o **AMBEServer** produce **AMBE** para transmitir.

**ffmpeg** debe estar instalado en el sistema operativo.

Configura **`TTS_VOCODER_CMD`** o **`TTS_AMBESERVER_HOST`** / **`TTS_AMBESERVER_PORT`** en `adn-voice.yaml` para codificación; ver comentarios en `adn-voice.example.yaml`.

## Anti-colisión (QSO) con anuncios

El plugin reproduce **un anuncio por TG a la vez**; los demás del mismo TG esperan en orden, con 1,5 s entre uno y otro. Un ítem que se dispara con su TG al aire se reintenta cada 3 s. Antes de elegir el slot espera a que el TG lleve `tg_quiet_s` en silencio (`config.yaml` del plugin, 3 s por defecto; `0` lo desactiva): ningún cambio que empiece o termine en ese TG desde cualquier hotspot, MASTER, bridge u OpenBridge, para que un anuncio nunca empiece en la pausa entre dos cambios de un QSO. Mientras hay voz al aire vuelve a mirar cada 5 s; en una pausa empieza apenas el TG lleva el tiempo suficiente en silencio. El slot lo da `voice_slot_for_tg` (donde el TG tiene una sesión dinámica o una pierna de bridge activa en el MASTER, luego TS2, luego TS1); mientras todos los slots están ocupados reintenta cada 5 s, hasta 60 veces, y después se salta esa reproducción. Las tramas salen cada 58 ms tras un retardo inicial de 0,5 s.

El plugin envía cada trama con `send_dmrd`, y el núcleo la inyecta como **PTT sintético de hotspot** en `PROXY.TARGET_SYSTEM` (el mismo MASTER que usa el proxy integrado). El enrutamiento reparte a hotspots puenteados y piernas OPENBRIDGE; los peers locales en ese MASTER siguen recibiendo tramas vía `send_system`. La voz enrutada puede igual tomar la pierna TX del slot (cada hotspot se queda con el stream que oye primero); solo una radio que habla en el mismo talkgroup, u otro stream de plugin en el slot, corta el anuncio. Una trama que el enrutado rechaza se reproduce igual a los hotspots del MASTER, con un WARNING por stream.

Los avisos del núcleo (ident de voz, aviso de desconexión) ocupan el **TS2** mientras suenan; una radio u otro stream en el slot los corta. En un MASTER compartido el ident va a un hotspot a la vez, como la respuesta del TG 4000 y los 999x a demanda, y ocupa solo el slot de ese hotspot. El anuncio de otro servidor que llega por OpenBridge es voz normal de la malla y no recibe esa reserva.

## Cola de emisión

Las **emisiones** en paralelo en **TG distintas** pueden ejecutarse a la vez; las emisiones en el **mismo TG** se **serializan** para que un anuncio termine antes que otro en ese TG.

## Ver también

- [Configuración](configuration.md) — rutas de ficheros de voz.
- [Echo](echo.md) — servicio de reproducción separado.
- [Números especiales](special-numbers.md) — 5000, 999x, comportamiento relacionado con grabación.
