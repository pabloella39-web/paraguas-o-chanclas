"""Vídeos especiales de Paraguas o Chanclas.

- Fin de semana (viernes por la tarde): ¿playa, monte o sofá? Previsión del sábado y del domingo.
- Avisos de AEMET: cuando hay avisos naranjas o rojos (DANA, temporal, calor extremo…), un vídeo especial.

  python -m tiempo.especiales finde [--publicar] [--esperar] [--demo] [--fecha AAAA-MM-DD]
  python -m tiempo.especiales avisos [--publicar] [--demo]

Llegan como borrador a TikTok (igual que el parte) y se suben a YouTube Shorts.
"""
from __future__ import annotations

from . import promesas as _prom

import argparse
import copy
import io
import json
import logging
import math
import os
import random
import re
import tarfile
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFilter

from . import cumplido, eleven, musica, voz
from . import guion as g
from .config import (ANCHO, DURACION_MAX, DURACION_MIN, DURACION_OBJETIVO, MODELO_CLAUDE, RAIZ, VISTA_GENERAL,
                     VOCES, voz_del_dia)
from .contexto import notas_rango
from .poblaciones import titular_aviso, titular_avisos
from .horario import ahora
from .mapa import fuente
from .video import MAPA_H, MAPA_Y0, Compositor, renderizar

log = logging.getLogger("tiempo.especiales")
HISTORIAL = RAIZ / "historial_especiales"
ACENTO = (255, 196, 45)
MESES_CORTOS = ["ENE", "FEB", "MAR", "ABR", "MAY", "JUN", "JUL", "AGO", "SEP", "OCT", "NOV", "DIC"]


# ================================================================ duración (los avisos son cortos)
from contextlib import contextmanager


@contextmanager
def duracion(dmin: float, dmax: float, dobj: float):
    """Cambia temporalmente el rango de duración (65-70 s por defecto) para un vídeo especial."""
    import sys
    from . import main as M
    mods = [M, sys.modules[__name__]]
    viejos = [(m, m.DURACION_MIN, m.DURACION_MAX, m.DURACION_OBJETIVO) for m in mods]
    for m in mods:
        m.DURACION_MIN, m.DURACION_MAX, m.DURACION_OBJETIVO = dmin, dmax, dobj
    try:
        yield
    finally:
        for m, a, b, c in viejos:
            m.DURACION_MIN, m.DURACION_MAX, m.DURACION_OBJETIVO = a, b, c


DURACION_SEMANA = (90.0, 150.0, 110.0)   # el más importante: bien explicado, hasta 2:30
DURACION_FINDE = (70.0, 150.0, 90.0)   # el finde lleva dos días (y a veces avisos): algo más de margen
VOZ_USADA = ""   # voz del especial que se está haciendo (para alternar con el siguiente vídeo)


# ================================================================ voz (común)
def _completar_avisos_dias(guion: dict):
    """En el semanal/finde: si el bloque «avisos_<día>» se deja algún sitio con aviso naranja o rojo, se añade."""
    segs = guion.get("segmentos") or {}
    for k, grupos in (AVISOS_DIA or {}).items():
        clave = f"avisos_{k}"
        if clave not in segs:
            continue
        texto = _norm_txt(segs[clave])
        for gr in grupos or []:
            if gr["nivel"] not in ("naranja", "rojo"):
                continue
            faltan = []
            for sitio in sitios_aviso(gr):
                claves = [w for w in _norm_txt(sitio).replace(",", " ").split()
                          if (len(w) > 3 or w in ("sur", "este")) and w not in ("litoral", "zona", "area", "zonas")]
                if claves and not all(w in texto for w in claves):
                    faltan.append(sitio)
            if faltan:
                lista = faltan[0] if len(faltan) == 1 else ", ".join(faltan[:-1]) + " y " + faltan[-1]
                segs[clave] = segs[clave].rstrip() + (f" También aviso {gr['nivel']} por "
                                                      f"{nombre_fen(gr['fenomeno']).lower()} en {lista}.")
                texto = _norm_txt(segs[clave])


def _recortar(guion: dict, bloques: list[str], proporcion: float):
    """Recorta frases del final de los bloques más largos hasta quedarse en «proporcion» de las palabras. El gancho, el
    cierre y los bloques de avisos (los sitios con aviso se nombran siempre) no se tocan."""
    import re
    segs = guion["segmentos"]
    # (los de avisos se recortan también, pero siempre conservan su primera frase: ahí van los naranjas y rojos)
    intocables = {"intro", "cierre", "aviso", "aviso2", "aviso3", "zonas", "zonas2", "zonas3", "sigue", "temporal"}
    total = sum(len(segs[b].split()) for b in bloques)
    objetivo = total * proporcion
    frases = {b: re.split(r"(?<=[.!?])\s+", segs[b].strip()) for b in bloques if b not in intocables}

    def protegida(b, f):   # las frases de avisos naranja o rojo no se recortan nunca
        return b.startswith("aviso") and re.search(r"naranja|rojo|También aviso", f, re.I)

    def opciones():
        """(prioridad, -largo del bloque, bloque, índice de frase): se quita primero lo de menor prioridad."""
        out = []
        for b, fs in frases.items():
            if len(fs) < 2:
                continue
            largo = len(segs[b].split())
            for i, f in enumerate(fs):
                if protegida(b, f):
                    continue
                if not b.startswith("aviso") and re.search(r"\bayer\b|midió|marcó", f, re.I):
                    out.append((0, -largo, b, i))          # el dato de ayer, lo primero que sobra
                elif b.startswith("aviso"):
                    if i > 0:
                        out.append((2, -largo, b, i))      # amarillos, olas... antes que dejar un día en nada
                elif i > 0:
                    out.append((1 if len(fs) > 2 else 3, -largo, b, i))
        return out

    while sum(len(segs[b].split()) for b in bloques) > objetivo:
        ops = opciones()
        if not ops:
            break
        _, _, b, i = min(ops, key=lambda o: (o[0], o[1], -o[3]))
        frases[b].pop(i)
        segs[b] = " ".join(frases[b])
    log.warning("Guion recortado: de %d a %d palabras", total, sum(len(segs[b].split()) for b in bloques))


def locutar(escribir, trabajo: Path, tipo_voz: str, demo: bool):
    """escribir(factor, plantilla) -> guion con 'segmentos' y 'orden'. Devuelve (guion, plan, total, trozos, motor)."""
    from .main import COLA_ELEVEN, INICIO, VEL_MAX, VEL_MIN, _habla_objetivo, plan_eleven, planificar
    if not demo and eleven.disponible(tipo_voz):
        from . import main as _m
        # con avisos naranja o rojo el vídeo puede pasar de 1:40 (hasta ~2:25) para explicarlos bien
        _m.HAY_AVISOS_GRAVES[0] = any(x["nivel"] in ("naranja", "rojo") for v in AVISOS_DIA.values() for x in v or []) \
            or MODO_AVISO[0]
        # semanal, media semana y finde: los más importantes, todo bien explicado, hasta 2:30
        _m.MAXIMO_ESPECIAL[0] = 0.0 if MODO_AVISO[0] else 150.0
        try:
            objetivo = DURACION_OBJETIVO - INICIO - COLA_ELEVEN - 0.2
            meta = eleven.ritmo(eleven.voz_id(tipo_voz)) * objetivo
            factor = 1.0
            for _ in range(3):
                guion = escribir(factor, False)
                _completar_avisos_dias(guion)
                bloques = [s for s in guion["orden"] if guion["segmentos"].get(s, "").strip()]
                largo = eleven.longitud_hablada([guion["segmentos"][s] for s in bloques])
                if abs(largo - meta) / meta <= 0.08 or guion.get("origen") != "claude":
                    break
                factor *= meta / largo
            # Si el guion sigue largo (el 8/11 salió un semanal de 3 minutos) se recorta, pero SOLO lo que no cabe en el
            # máximo (1:40, o ~2:25 con avisos naranja/rojo): recortar hasta el objetivo dejaba el vídeo más corto que
            # antes y con menos explicación
            cabe = meta * (_m.maximo_absoluto() - INICIO - COLA_ELEVEN - 1.5) / objetivo
            if largo > cabe:
                _recortar(guion, bloques, cabe / largo)
            wav, dur, lim, pal = eleven.sintetizar([guion["segmentos"][s] for s in bloques], tipo_voz, trabajo, "esp")
            plan, total, wav = plan_eleven(bloques, wav, dur, lim, pal)
            return guion, plan, total, [(wav, INICIO)], f"elevenlabs ({eleven.modelo()})"
        except Exception as e:  # noqa: BLE001
            log.warning("ElevenLabs no disponible (%s): voz gratuita", e)
            from .main import avisar_voz_gratuita
            avisar_voz_gratuita(str(e)[:200], f"Especial ({MODO_SEMANA if 'MODO_SEMANA' in globals() else 'especial'})")
    factor, mejor = 1.0, None
    for intento in range(3):
        guion = escribir(factor, demo)
        bloques = [s for s in guion["orden"] if guion["segmentos"].get(s, "").strip()]
        objetivo = _habla_objetivo(len(bloques))
        vel = voz.velocidad_base()
        for ajuste in range(3):
            wavs = [voz.sintetizar(guion["segmentos"][s], trabajo / f"e{intento}{ajuste}_{s}.mp3", demo, vel)
                    for s in bloques]
            durs = [voz.duracion(w) for w in wavs]
            mejor = (guion, bloques, wavs, durs)
            habla = sum(durs)
            nueva = min(max(round((1 + vel / 100) * habla / objetivo * 100 - 100), VEL_MIN), VEL_MAX)
            if abs(habla - objetivo) <= 1.0 or nueva == vel:
                break
            vel = nueva
        if abs(habla - objetivo) <= 2.5 or guion.get("origen") != "claude":
            break
        factor *= objetivo / habla
    guion, bloques, wavs, durs = mejor
    try:
        plan, total = planificar(bloques, wavs, durs)
    except RuntimeError as e:
        if not demo and not os.environ.get("PERMITIR_PLANTILLA"):
            raise
        log.warning("%s → plantilla", e)
        guion = escribir(0.85, True)
        bloques = [s for s in guion["orden"] if guion["segmentos"].get(s, "").strip()]
        wavs = [voz.sintetizar(guion["segmentos"][s], trabajo / f"p_{s}.mp3", demo, VEL_MAX) for s in bloques]
        plan, total = planificar(bloques, wavs, [voz.duracion(w) for w in wavs])
    return guion, plan, total, [(p["wav"], p["inicio"]) for p in plan], "edge-tts"


def _variedad_nota() -> str:
    """Ganchos ya usados, para que el guionista no repita fórmula (ver tiempo/variedad.py)."""
    try:
        from . import variedad
        return variedad.nota()
    except Exception:  # noqa: BLE001
        return ""


def _claude_json(manual_clave, limite=None, prompt: str = None) -> dict:
    """Primero el guion escrito con el plan de Claude (tiempo/manual.py); si no llega, la API."""
    if prompt is None:  # llamada antigua: _claude_json(prompt)
        manual_clave, limite, prompt = None, None, manual_clave
    if manual_clave:
        from . import manual
        g_ = manual.responder(manual_clave, prompt, limite)
        if g_:
            return g_
    clave = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not clave:
        raise RuntimeError("Sin ANTHROPIC_API_KEY")
    r = requests.post("https://api.anthropic.com/v1/messages",
                      headers={"x-api-key": clave, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                      json={"model": os.environ.get("CLAUDE_MODEL", MODELO_CLAUDE), "max_tokens": 12000,
                            "messages": [{"role": "user", "content": prompt}]}, timeout=240)
    r.raise_for_status()
    texto = "".join(b.get("text", "") for b in r.json()["content"] if b.get("type") == "text")
    return json.loads(re.search(r"\{.*\}", texto, re.S).group(0))


def _producir(nombre: str, guion, plan, total, trozos, comp_kwargs: dict, prev, extremos, cabecera: str,
              salida: Path, trabajo: Path) -> Path:
    for p in plan:
        p["texto"] = guion["segmentos"][p["seg"]]
    audio = trabajo / "pista.wav"
    voz.montar_pista(trozos, total, musica.generar(total, ahora().date()), audio)
    comp = Compositor(prev, plan, total, cabecera, extremos, guion.get("titular", ""), fecha=ahora().date(),
                      **comp_kwargs)
    video = salida / f"{nombre}.mp4"
    log.info("Renderizando %.2f s…", total)
    renderizar(comp, audio, video, total)
    real = voz.duracion(video)
    # vale si está en el rango o si dura lo planeado (la locución pudo alargar el vídeo dentro del máximo permitido)
    if not (DURACION_MIN <= real <= DURACION_MAX or abs(real - total) <= 1.5):
        raise RuntimeError(f"El vídeo dura {real:.2f} s")
    return video


# ================================================================ fin de semana
PROMPT_FINDE = """Eres el guionista de "Paraguas o Chanclas", un canal de TikTok sobre el tiempo en España con humor
ligero (sin palabrotas, sin política). Es viernes por la noche: toca el vídeo del FIN DE SEMANA. IMPORTANTE: hoy NO
sale el parte diario: este vídeo es TAMBIÉN el parte de MAÑANA SÁBADO, así que el bloque del sábado es el más largo y
detallado (recorre España por zonas con las ciudades destacadas, sus cifras y un consejo; Ceuta y Melilla solo si tienen algo relevante). Usa SOLO estos datos
(no inventes temperaturas, lluvias ni avisos). Lo lee {presenta} con voz sintética.

Sábado {sab} y domingo {dom}. Datos por ciudad (grados, lluvia = probabilidad máxima del día en %, lluvia_mm = litros previstos;
con menos de 1 litro son lloviznas y con menos del 70 % o de 2 litros nunca digas lluvia segura;
con 5 litros o más di cuántos litros por metro cuadrado caerán):
SÁBADO: {datos_sab}
DOMINGO: {datos_dom}
Otras ciudades para el bloque largo del sábado (nómbralas si tienen algo más llamativo que las de siempre, para variar:
Vigo u Ourense en vez de A Coruña, Gijón en vez de Oviedo, Córdoba en vez de Sevilla, Burgos o León…): {extra}

DÍAS TRANQUILOS (sin avisos naranja/rojo, sin lluvia importante ni temperaturas extremas): el gancho NO puede ser
"cuatro gotas en una ciudad" ni un dato local flojo, porque a quien no es de allí no le importa y desliza. Abre con un
gancho HUMANO para toda España: el plan del día o del finde, un evento del CONTEXTO DEL DÍA (Halloween, festivo,
puente, cambio de hora), qué ropa ponerse, tender la ropa, terraza o manta ("Este finde es día de terraza en casi toda
España, menos en un sitio."). Y el cierre termina con UNA pregunta que se conteste en una o dos palabras y genere
debate ("¿Chaqueta o manga corta mañana? Te leo.", "¿Terraza o sofá este finde?", "¿Castañas o disfraz?"): los
comentarios son lo que hace que TikTok reparta el vídeo.
Varía la fórmula del arranque ("Ojo" vale de vez en cuando, pero no siempre).
PRIMERA FRASE de la intro: MÁXIMO 8 PALABRAS, corta y seca (ej. "Finde de sol, salvo en dos sitios."); luego ya amplías.
RETENCIÓN: la intro NO saluda: arranca con lo más llamativo del finde (¿se estropea el domingo?, ¿último finde
de playa?, ¿frío de verdad?) y promete que al final dirás dónde está el mejor plan del fin de semana.
Habla de tú, frases que fluyan, nada de listas ni dos puntos, números en cifras con "grados" o "por ciento".
Interpela a la gente de alguna ciudad. Ciudades por su nombre (S.C. Tenerife = Santa Cruz de Tenerife).

Festivos y fiestas este finde (los marcados [SIEMPRE] se nombran siempre, en el bloque de su día y ligados al
tiempo; el resto, solo si no hay nada más relevante): {fiestas}

Bloques (palabras aproximadas por bloque: {palabras}; total ≈ {total}):
- intro: gancho + promesa del final. {promesa}
- sabado: cómo será el sábado en España (lo destacado, agrupando zonas).
- domingo: cómo cambia (o no) el domingo.
- general: la recompensa: dónde está el mejor plan del finde (sol y buena temperatura) y dónde mejor sofá y manta,
  con sus cifras.
- cierre: pregunta para comentarios ("¿qué plan tienes este finde?", "¿playa, monte o sofá?") y que sigan la cuenta
  para tener el tiempo de cada día. NUNCA digas horas de publicación.

"titular": 2 a 5 palabras en MAYÚSCULAS, máx. 26 caracteres, sin emojis (ej. "FINDE PASADO POR AGUA").
"caption": una frase gancho AFIRMATIVA (máx. 90 caracteres) con el dato más llamativo (sitio + cifra o día), con 1 o 2 emojis, sin hashtags; NUNCA una pregunta de elegir entre dos cosas («¿X o Y?»).

Responde SOLO con JSON: {{"segmentos": {{"intro": "...", "sabado": "...", "domingo": "...", "general": "...",
"cierre": "..."}}, "titular": "...", "caption": "..."}}"""
PALABRAS_FINDE = {"intro": 22, "sabado": 56, "domingo": 36, "general": 30, "cierre": 12}


def _resumen(prev):
    return [{k: c[k] for k in ("nombre", "tmax", "tmin", "lluvia", "lluvia_mm", "icono") if c.get(k) is not None}
            for c in prev]


def _mejor_plan(prev_s, prev_d):
    def nota(c):
        return c["tmax"] - c["lluvia"] / 8 - (8 if c["icono"] in ("lluvia", "tormenta", "nieve") else 0)
    pares = [(cs, cd) for cs in prev_s for cd in prev_d if cs["nombre"] == cd["nombre"]]
    mejor = max(pares, key=lambda p: nota(p[0]) + nota(p[1]))
    peor = min(pares, key=lambda p: nota(p[0]) + nota(p[1]))
    return mejor, peor


def guion_finde(prev_s, prev_d, sab: date, dom: date, factor: float, presenta: str, plantilla: bool) -> dict:
    orden = ["intro"] + [x for d in ("sabado", "domingo") for x in ([f"avisos_{d}"] if d in AVISOS_BLOQUE else []) + [d]] \
        + ["general", "cierre"]
    base = dict(PALABRAS_FINDE)
    for d in AVISOS_BLOQUE:
        base[f"avisos_{d}"] = 20
        base[d] = max(16, base[d] - 14)
    palabras = {k: max(8, round(v * factor)) for k, v in base.items()}
    if not plantilla:
        try:
            gg = _claude_json(f"finde-{ahora().date().isoformat()}", "19:50", PROMPT_FINDE.format(promesa=_variedad_nota() + _prom.nota("finde", ahora().date()), presenta=presenta, sab=g.fecha_larga(sab), dom=g.fecha_larga(dom),
                                                  datos_sab=json.dumps(_resumen(prev_s), ensure_ascii=False),
                                                  datos_dom=json.dumps(_resumen(prev_d), ensure_ascii=False),
                                                  palabras=json.dumps(palabras), total=sum(palabras.values()),
                                                  fiestas=(" ".join(notas_rango(sab, dom)) or "(ninguno)") + _dato_real() + NOTA_LLUVIA[0],
                                                  extra=json.dumps(_extra_por_region(), ensure_ascii=False)))
            orden = _sin_bloques_vacios(orden, gg)
            if all(gg["segmentos"].get(s) for s in orden):
                gg.update(origen="claude", orden=orden)
                return gg
        except Exception as e:  # noqa: BLE001
            log.warning("Guion del finde con Claude falló: %s", e)
    if not plantilla and not os.environ.get("PERMITIR_PLANTILLA"):
        raise RuntimeError("Sin guion escrito ni API: no se publica la plantilla básica")
    (ms, md), (ps, pd) = _mejor_plan(prev_s, prev_d)
    lluvia_s = [g._nombre(c) for c in prev_s if c["lluvia"] >= 50]
    lluvia_d = [g._nombre(c) for c in prev_d if c["lluvia"] >= 50]
    seg = {
        "intro": ("¿Finde de terraza o de manta? Te lo cuento en un minuto, y al final, dónde está el mejor plan "
                  "de España."),
        "sabado": ("El sábado, " + (f"ojo a la lluvia en {' y '.join(lluvia_s[:2])}, " if lluvia_s else
                                    "pocas nubes que echarse a la cara, ")
                   + f"con máximas de hasta {max(c['tmax'] for c in prev_s)} grados."),
        "domingo": ("Y el domingo, " + (f"lluvia en {' y '.join(lluvia_d[:2])}" if lluvia_d else "tranquilo")
                    + f", con máximas de hasta {max(c['tmax'] for c in prev_d)} grados."),
        "general": (f"Lo prometido: el mejor plan, {g._nombre(ms)}, con {ms['tmax']} grados el sábado y "
                    f"{md['tmax']} el domingo. Y para sofá y manta, {g._nombre(ps)}."),
        "cierre": "¿Y tú, qué plan tienes este finde? Cuéntamelo en comentarios y sígueme para el tiempo de cada día.",
    }
    return {"segmentos": seg, "orden": orden, "titular": "¿QUÉ TIEMPO HARÁ EL FINDE?",
            "caption": "¿Playa, monte o sofá? El tiempo del finde 👇", "origen": "plantilla"}


def caption_finde(prev_s, prev_d, sab, dom, gancho) -> str:
    from .descripcion import _estacion
    (ms, md), _ = _mejor_plan(prev_s, prev_d)
    calor = max(prev_s + prev_d, key=lambda c: c["tmax"])
    lineas = [f"El tiempo del fin de semana en España, {sab.day}-{dom.day} de {g.MESES[dom.month - 1]} 🇪🇸",
              f"☀️ Mejor plan: {ms['nombre']} ({ms['tmax']}° / {md['tmax']}°)",
              f"🔥 Máxima del finde: {calor['tmax']}° en {calor['nombre']}"]
    llueve = sorted({c["nombre"] for c in prev_s + prev_d if c["lluvia"] >= 50})
    if llueve:
        lineas.append("🌧️ Lluvia en " + ", ".join(llueve[:3]))
    tags = ["#eltiempo", "#finde", "#tiempofindesemana", "#paraguasochanclas"]
    return (f"{(gancho or '¿Playa, monte o sofá? 👇').strip()}\n\n" + "\n".join(lineas) + "\n\n" + " ".join(tags))[:2200]


def fin_de_semana(viernes: date, salida: Path, demo: bool = False) -> dict:
    from .fuentes import obtener_previsiones, previsiones_demo
    sab, dom = viernes + timedelta(days=1), viernes + timedelta(days=2)
    salida.mkdir(parents=True, exist_ok=True)
    trabajo = salida / "trabajo"
    trabajo.mkdir(exist_ok=True)
    if demo:
        prev_s, _ = previsiones_demo()
        prev_d = copy.deepcopy(prev_s)
        rnd = random.Random(3)
        for c in prev_d:
            c["tmax"] += rnd.choice([-3, -2, 0, 1])
            c["lluvia"] = min(100, c["lluvia"] + rnd.choice([0, 20, 40]))
    else:
        clave_google = os.environ.pop("GOOGLE_WEATHER_API_KEY", None)  # Google solo da el día de hoy
        try:
            prev_s, _ = obtener_previsiones(sab)
            from .fuentes import EXTRA
            EXTRA_SEMANA[:] = list(EXTRA)   # otras ciudades para el bloque largo del sábado
            prev_d, _ = obtener_previsiones(dom)
            EXTRA_DOMINGO[:] = list(EXTRA)
        finally:
            if clave_google:
                os.environ["GOOGLE_WEATHER_API_KEY"] = clave_google
    if not demo:
        PREVS_DIA.clear(); PREVS_DIA.update({"sabado": prev_s, "domingo": prev_d})
        _preparar_avisos({"sabado": sab, "domingo": dom})
        _preparar_lluvia({"sabado": prev_s, "domingo": prev_d}, {"sabado": sab, "domingo": dom})
        _contraste_dias({"sabado": prev_s, "domingo": prev_d})
    tipo_voz = os.environ.get("VOZ_TIPO") or "masculina"   # vídeos importantes: voz masculina
    global VOZ_USADA
    VOZ_USADA = tipo_voz
    voz.elegir_voz(VOCES[tipo_voz])
    guion, plan, total, trozos, motor = locutar(
        lambda f, pl: guion_finde(prev_s, prev_d, sab, dom, f, VOCES[tipo_voz]["presenta"], pl),
        trabajo, tipo_voz, demo)
    todos = prev_s + prev_d
    extremos = {"calor": max(todos, key=lambda c: c["tmax"]), "frio": min(todos, key=lambda c: c["tmin"])}
    rango = f"{sab.day} {MESES_CORTOS[sab.month - 1]} · {dom.day} {MESES_CORTOS[dom.month - 1]}"
    PREVS_DIA.clear(); PREVS_DIA.update({"sabado": prev_s, "domingo": prev_d})
    BARRA[0] = ["sabado", "domingo"]
    (ms, _), _ = _mejor_plan(prev_s, prev_d)
    kwargs = {
        "datos_seg": {"sabado": (m_sab := g.prev_para_mapa(prev_s, [guion["segmentos"].get("sabado", "")], EXTRA_SEMANA)),
                      "domingo": g.prev_para_mapa(prev_d, [guion["segmentos"].get("domingo", "")], EXTRA_DOMINGO),
                      "intro": [], "general": m_sab, "cierre": m_sab},   # resumen final también sin huecos
        "capas_fondo": _con_lluvia(_capas_dias()), "capas_encima": _capas_encima_dias(), "barra_dias": BARRA[0],
        "vistas": _kwargs_avisos({"sabado": f"SÁBADO {sab.day}", "domingo": f"DOMINGO {dom.day}"})["vistas"],
        "sin_marcadores": _kwargs_avisos({"sabado": "", "domingo": ""})["sin"],
        "pills": {**_kwargs_avisos({"sabado": f"SÁBADO {sab.day}", "domingo": f"DOMINGO {dom.day}"})["pills"],
                  "sabado": f"SÁBADO {sab.day}", "domingo": f"DOMINGO {dom.day}", "general": "EL MEJOR PLAN DEL FINDE",
                  "promesa": _prom.pill("finde", ahora().date())},
        "portada_txt": ("EL TIEMPO DEL FINDE", "FIN DE SEMANA", rango,
                        ((f"MEJOR PLAN: {ms['nombre'].upper()} {ms['tmax']}°", (255, 196, 45)),
                         (f"MÁX {extremos['calor']['tmax']}° · MÍN {extremos['frio']['tmin']}°", (140, 205, 255)))),
    }
    video = _producir(f"finde_{sab.isoformat()}", guion, plan, total, trozos, kwargs, prev_s, extremos,
                      f"FIN DE SEMANA {rango}", salida, trabajo)
    caption = caption_finde(prev_s, prev_d, sab, dom, guion.get("caption") if guion.get("origen") == "claude" else None)
    return {"tipo": "finde", "fecha": viernes.isoformat(), "video": str(video), "caption": caption,
            "titular": guion.get("titular"), "motor_voz": motor, "origen_guion": guion.get("origen"),
            "duracion": round(voz.duracion(video), 2), "guion": guion["segmentos"]}


# ================================================================ la semana que viene (domingo por la noche)
DIAS_SEMANA = ["lunes", "martes", "miercoles", "jueves", "viernes"]
NOMBRE_DIA = {"lunes": "LUNES", "martes": "MARTES", "miercoles": "MIÉRCOLES", "jueves": "JUEVES", "viernes": "VIERNES",
              "sabado": "SÁBADO", "domingo": "DOMINGO"}
# Dos ediciones: domingo por la noche (de lunes a viernes) y miércoles por la noche (lo que queda de semana + finde)
MODOS_SEMANA = {
    "semana": {"dias": ["lunes", "martes", "miercoles", "jueves", "viernes"], "titulo": "LA SEMANA QUE VIENE",
               "subtitulo": "DE LUNES A VIERNES", "cuando": "Es domingo por la noche: toca el vídeo de LA SEMANA QUE VIENE",
               "rango_txt": "de lunes a viernes", "archivo": "semana"},
    "resto": {"dias": ["jueves", "viernes", "sabado", "domingo"], "titulo": "LO QUE QUEDA DE SEMANA",
              "subtitulo": "DE JUEVES A DOMINGO", "cuando": "Es miércoles por la noche: toca LO QUE QUEDA DE SEMANA Y EL "
              "FIN DE SEMANA (de jueves a domingo); da importancia al finde y a los planes", "rango_txt":
              "de jueves a domingo", "archivo": "resto"},
}
MODO_SEMANA = "semana"


def _dias():
    return MODOS_SEMANA[MODO_SEMANA]["dias"]


def _hablado(d: str) -> str:
    return {"miercoles": "miércoles", "sabado": "sábado"}.get(d, d)
PALABRAS_SEMANA = {"intro": 20, "lunes": 24, "martes": 22, "miercoles": 22, "jueves": 22, "viernes": 24,
                   "general": 26, "cierre": 12}
PROMPT_SEMANA = """Eres el guionista de "Paraguas o Chanclas", un canal de TikTok sobre el tiempo en España con humor
ligero (sin palabrotas, sin política). {cuando}, para que la gente se organice. Usa SOLO estos datos (no inventes). Lo lee {presenta} con voz sintética.

Datos por día y ciudad (grados, lluvia = probabilidad máxima del día en %, lluvia_mm = litros previstos;
con menos de 1 litro son lloviznas y con menos del 70 % o de 2 litros nunca digas lluvia segura; a varios días vista
mejor 'posibles chubascos' que afirmaciones rotundas; con 5 litros o más di cuántos litros por metro cuadrado):
{datos}

Varía la fórmula del arranque ("Ojo" vale de vez en cuando, pero no siempre).
PRIMERA FRASE de la intro: MÁXIMO 8 PALABRAS, corta y seca (ej. "Finde de sol, salvo en dos sitios."); luego ya amplías.
RETENCIÓN: la intro NO saluda: arranca con lo más llamativo de la semana (¿vuelve la lluvia el miércoles?, ¿bajón
de temperaturas?, ¿semana de sol?) y promete que al final dirás cuál es el mejor día de la semana y cuál el peor. {promesa}
Un bloque por día, {rango_txt}: lo destacado de ese día en España, agrupando zonas, con alguna ciudad concreta
y un consejo práctico (paraguas, chaqueta, tender la ropa, ir en bici...). Habla de tú, frases que fluyan, nada de
listas ni dos puntos, números en cifras con "grados" o "por ciento". Ciudades por su nombre.
- general: la recompensa: el mejor día de la semana y el peor (y por qué), con alguna cifra.
- cierre: pregunta para comentarios ("¿qué día te toca mojarte?", "¿qué plan tienes esta semana?") y que sigan la
  cuenta para tener el tiempo de cada día. NUNCA digas horas de publicación.
IMPORTANTE: hoy NO sale el parte diario: este vídeo es TAMBIÉN el parte de MAÑANA ({primero}). Su bloque es el
más largo y detallado: recorre España por zonas (norte, interior, Mediterráneo, sur, islas) con las ciudades
destacadas, sus cifras y un consejo (Ceuta y Melilla solo si tienen algo relevante). Los demás días, más breves:
solo lo destacado. Si mañana pasa algo llamativo (lluvia fuerte, rachas, calor, frío), la intro puede abrir con ello.
Festivos y fiestas en estos días (los marcados [SIEMPRE] se nombran siempre, cada uno en el bloque de su día y
ligado al tiempo; el resto, solo si no hay nada más relevante): {fiestas}
Para el bloque de mañana tienes además otras ciudades de cada región: {extra}
VARIEDAD: no nombres siempre las mismas capitales; si una de estas otras ciudades tiene algo más llamativo (más
lluvia, más calor o frío, más viento), nómbrala a ella (Vigo, Ourense o Pontevedra en vez de A Coruña; Gijón en vez de
Oviedo; Córdoba o Jaén en vez de Sevilla; Burgos o León en el interior...). Más repetidas en los últimos vídeos (solo
si son la noticia): {repetidas}.
DÍAS TRANQUILOS (sin avisos naranja/rojo, sin lluvia importante ni temperaturas extremas): el gancho NO puede ser
"cuatro gotas en una ciudad" ni un dato local flojo, porque a quien no es de allí no le importa y desliza. Abre con un
gancho HUMANO para toda España: el plan del día o del finde, un evento del CONTEXTO DEL DÍA (Halloween, festivo,
puente, cambio de hora), qué ropa ponerse, tender la ropa, terraza o manta ("Este finde es día de terraza en casi toda
España, menos en un sitio."). Y el cierre termina con UNA pregunta que se conteste en una o dos palabras y genere
debate ("¿Chaqueta o manga corta mañana? Te leo.", "¿Terraza o sofá este finde?", "¿Castañas o disfraz?"): los
comentarios son lo que hace que TikTok reparta el vídeo.
Palabras aproximadas por bloque: {palabras}; total ≈ {total}. Es crucial respetarlo.

"titular": 2 a 5 palabras en MAYÚSCULAS, máx. 26 caracteres, sin emojis (ej. "SEMANA PASADA POR AGUA").
"caption": una frase gancho AFIRMATIVA (máx. 90 caracteres) con el dato más llamativo (sitio + cifra o día), con 1 o 2 emojis, sin hashtags; NUNCA una pregunta de elegir entre dos cosas («¿X o Y?»).

Responde SOLO con JSON: {{"segmentos": {{"intro": "...", {claves_dias}, "general": "...", "cierre": "..."}},
"titular": "...", "caption": "..."}}"""


EXTRA_SEMANA: list = []


AVISOS_TXT = [""]   # avisos y oleaje previstos para los días del vídeo (lo rellenan la_semana y fin_de_semana)
AVISOS_DIA = {}
BARRA: list = [[]]   # días de la barra «L M X J V» del semanal / «S D» del finde
MODO_AVISO = [False]   # el vídeo que se está haciendo es de aviso naranja/rojo
EXTRAS_DIA: dict = {}      # ciudades extra (Ourense, León, Ciudad Real...) de cada día del semanal
EXTRA_DOMINGO: list = []
AVISOS_BLOQUE = []
MESES_LARGOS = ["ENERO", "FEBRERO", "MARZO", "ABRIL", "MAYO", "JUNIO", "JULIO", "AGOSTO", "SEPTIEMBRE", "OCTUBRE",
                "NOVIEMBRE", "DICIEMBRE"]
COMUNIDAD_PROV = {
    "A Coruña": "Galicia", "Lugo": "Galicia", "Ourense": "Galicia", "Pontevedra": "Galicia", "Asturias": "Asturias",
    "Cantabria": "Cantabria", "Bizkaia/Vizcaya": "País Vasco", "Gipuzkoa/Guipúzcoa": "País Vasco",
    "Araba/Álava": "País Vasco", "Navarra": "Navarra", "La Rioja": "La Rioja", "Huesca": "Aragón", "Zaragoza": "Aragón",
    "Teruel": "Aragón", "Girona": "Cataluña", "Barcelona": "Cataluña", "Tarragona": "Cataluña", "Lleida": "Cataluña",
    "Castelló/Castellón": "C. Valenciana", "València/Valencia": "C. Valenciana", "Alacant/Alicante": "C. Valenciana",
    "Murcia": "Murcia", "Illes Balears": "Baleares", "Madrid": "Madrid", "León": "Castilla y León",
    "Palencia": "Castilla y León", "Burgos": "Castilla y León", "Soria": "Castilla y León", "Zamora": "Castilla y León",
    "Valladolid": "Castilla y León", "Segovia": "Castilla y León", "Ávila": "Castilla y León",
    "Salamanca": "Castilla y León", "Guadalajara": "Castilla-La Mancha", "Cuenca": "Castilla-La Mancha",
    "Toledo": "Castilla-La Mancha", "Ciudad Real": "Castilla-La Mancha", "Albacete": "Castilla-La Mancha",
    "Cáceres": "Extremadura", "Badajoz": "Extremadura", "Huelva": "Andalucía", "Sevilla": "Andalucía",
    "Cádiz": "Andalucía", "Málaga": "Andalucía", "Córdoba": "Andalucía", "Jaén": "Andalucía", "Granada": "Andalucía",
    "Almería": "Andalucía", "Las Palmas": "Canarias", "Santa Cruz De Tenerife": "Canarias", "Ceuta": "Ceuta",
    "Melilla": "Melilla"}
PREVS_DIA = {}       # previsión de cada día (para las heladas y rachas del bloque de avisos)   # días con bloque propio de avisos (mapa de España con avisos, olas, nieve y niebla)


def _merece_bloque(k) -> bool:
    gr = AVISOS_DIA.get(k) or []
    ol, ni = MAR_NIEVE.get(k, ([], []))
    # solo si hay algo reseñable: aviso naranja o rojo, mar fuerte o nieve importante (los amarillos sueltos, no)
    pd = PREVS_DIA.get(k) or []
    return (any(NIVELES[x["nivel"]] >= 2 for x in gr)
            or any(o["olas"] >= 4 for o in ol) or any(n["cota"] < 1000 or n["cm"] >= 10 for n in ni)
            or any(c["tmax"] >= 40 or c["tmin"] <= -7 or c.get("granizo") for c in pd))
MAR_NIEVE = {}   # {día: (olas, nieve)} para dibujarlos en el mapa de cada día


def _preparar_avisos(dias: dict):
    """Avisos (coloreados en el mapa de su día) y oleaje fuerte, para el prompt de los especiales."""
    from .fuentes import COSTA, oleaje, texto_oleaje
    AVISOS_DIA.clear()
    try:
        AVISOS_DIA.update(avisos_por_dia(dias))
    except Exception as e:  # noqa: BLE001
        log.warning("Avisos por día: %s", e)
    for k, pd in PREVS_DIA.items():   # icono de tormenta donde hay aviso por tormentas ese día
        marcar_tormentas(pd, AVISOS_DIA.get(k))
    from .fuentes import nieve, texto_nieve
    olas, nieves = {}, {}
    for k, d in dias.items():
        olas[k] = oleaje(d)
        nieves[k] = nieve(d)
    MAR_NIEVE.clear()
    for k, d in dias.items():
        ol = [{"zona": z, "olas": m, **next((dict(lat=la, lon=lo) for zz, la, lo in COSTA if zz == z), {})}
              for z, m in olas[k]]
        MAR_NIEVE[k] = (ol, nieves[k])
    AVISOS_BLOQUE[:] = [k for k in dias if _merece_bloque(k)]
    ext = []
    for k in dias:
        pd = PREVS_DIA.get(k) or []
        cal = [f"{c['nombre']} {c['tmax']}°" for c in sorted(pd, key=lambda c: -c["tmax"]) if c["tmax"] >= 38][:2]
        fri = [f"{c['nombre']} {c['tmin']}°" for c in sorted(pd, key=lambda c: c["tmin"]) if c["tmin"] <= -5][:2]
        gra = [c["nombre"] for c in pd if c.get("granizo")][:3]
        tor = [c["nombre"] for c in pd if c.get("icono") == "tormenta"][:3]
        partes = ([f"calor extremo ({', '.join(cal)})"] if cal else []) + ([f"frío extremo ({', '.join(fri)})"] if fri else []) \
            + ([f"posible granizo ({', '.join(gra)})"] if gra else []) + ([f"tormentas ({', '.join(tor)})"] if tor else [])
        if partes:
            ext.append(f"{k}: " + "; ".join(partes))
    AVISOS_TXT[0] = texto_avisos(AVISOS_DIA) + texto_oleaje(olas) + texto_nieve(nieves)
    graves_ = any(x["nivel"] in ("naranja", "rojo") for v in AVISOS_DIA.values() for x in v or [])
    AVISOS_TXT[0] += ("\n\nDURACIÓN: respeta las palabras de cada bloque (no te alargues"
                      + (": hay aviso naranja o rojo, así que el bloque de avisos puede ser algo más largo)." if graves_
                         else "; si sobra algo, recorta lo menos importante)."))
    if ext:
        AVISOS_TXT[0] += ("\n\nFENÓMENOS DESTACADOS (salen en el mapa con su icono animado): " + " | ".join(ext)
                          + ". Menciónalos en su día: el granizo y las tormentas con prudencia ('posibles'), el calor o "
                            "el frío extremos con la cifra y un consejo.")
    try:   # la capital más fría / calurosa de esos días y, además, el sitio más extremo (un pueblo)
        from . import pueblos
        cf_, cc_, pf_, pc_ = [], [], [], []
        for k, d in dias.items():
            caps = PREVS_DIA.get(k) or []
            if caps:
                x = min(caps, key=lambda c: c["tmin"]); cf_.append((x["tmin"], k, x["nombre"]))
                x = max(caps, key=lambda c: c["tmax"]); cc_.append((x["tmax"], k, x["nombre"]))
            pr = pueblos.previstos(d, aemet=False)
            if pr.get("frio"):
                pf_.append((pr["frio"]["tmin"], k, f"{pr['frio']['nombre']} ({pr['frio']['provincia']})"))
            if pr.get("calor"):
                pc_.append((pr["calor"]["tmax"], k, f"{pr['calor']['nombre']} ({pr['calor']['provincia']})"))
        if cf_ and cc_:
            vf, kf, nf = min(cf_); vc, kc, nc = max(cc_)
            frio = f"la capital más fría, {nf}, con {vf} grados el {kf}"
            if pf_ and min(pf_)[0] < vf:
                v, k, n = min(pf_); frio += f"; y el sitio más frío de España, {n}, con {v} grados el {k}"
            calor = f"la capital más calurosa, {nc}, con {vc} grados el {kc}"
            if pc_ and max(pc_)[0] > vc:
                v, k, n = max(pc_); calor += f"; y el sitio más caluroso de España, {n}, con {v} grados el {k}"
            AVISOS_TXT[0] += (f"\n\nLO MÁS FRÍO Y LO MÁS CALUROSO DE ESOS DÍAS (capitales y pueblos): FRÍO: {frio}. "
                              f"CALOR: {calor}. Cuando lo digas, di las dos cosas: la capital y, si lo hay, el pueblo "
                              "aún más extremo con su provincia, esté donde esté.")
    except Exception as e:  # noqa: BLE001
        log.warning("Pueblos extremos no disponibles: %s", e)
    if AVISOS_BLOQUE:
        AVISOS_TXT[0] += ("\n\nBLOQUES DE AVISOS: " + ", ".join(f'"avisos_{k}"' for k in AVISOS_BLOQUE)
                          + ". Cada uno va justo ANTES del bloque de su día, con un mapa de España con los avisos, las "
                            "olas, la nieve y la niebla: resume ahí en 1-2 frases lo importante de ese día (nivel, zona, "
                            "dato: litros, olas, cota). En el bloque del día ya NO lo repitas: habla de temperaturas, "
                            "lluvia y planes.")


def _capas_dias() -> dict:
    """Días con bloque de avisos: ahí, avisos a tope; en el bloque del día, solo un tono suave sin leyenda."""
    out = {}
    for k, v in AVISOS_DIA.items():
        if not v:
            continue
        if k in AVISOS_BLOQUE:
            out[f"avisos_{k}"] = capa_avisos_suave(v, alfa=160)
            out[k] = capa_avisos_suave(v, alfa=60, leyenda=False)
        else:
            out[k] = capa_avisos_suave(v)
    return out


LLUVIA_DIA: dict = {}     # semanal / finde: {día más lluvioso: capa del mapa de lluvia en colores}
NOTA_LLUVIA = [""]


def _preparar_lluvia(prevs: dict, fechas: dict):
    """El día con más lluvia del semanal / finde lleva el mapa de lluvia en escala de colores (si llueve de verdad)."""
    LLUVIA_DIA.clear(); NOTA_LLUVIA[0] = ""
    cuenta = {d: sum(1 for c in prevs[d] if c.get("lluvia", 0) >= 50) for d in prevs}
    if not cuenta:
        return
    dia = max(cuenta, key=cuenta.get)
    if cuenta[dia] < 3:
        return
    try:
        from . import campos
        capa = campos.capa_lluvia(fechas[dia])
    except Exception as e:  # noqa: BLE001
        log.warning("Sin mapa de lluvia en el semanal: %s", e)
        return
    if capa:
        LLUVIA_DIA[dia] = capa
        NOTA_LLUVIA[0] = (f" MAPA DE LLUVIA: en el bloque del {_hablado(dia)} se funde el mapa de lluvia acumulada en "
                          "colores (de celeste a morado: de 1 a más de 120 litros). Dedícale una frase en ese bloque: "
                          "dónde caerá más («fíjate en las zonas en verde y amarillo: ahí caerán más de 15 litros»).")


def _contraste_dias(prevs: dict):
    """Semanal / finde: dónde AEMET y los modelos no se ponen de acuerdo (o coinciden todos), día a día."""
    try:
        from . import contraste
    except Exception:  # noqa: BLE001
        return
    dudas, seguro = [], []
    for d, prev in prevs.items():
        a = contraste.analizar(prev)
        dudas += [f"{_hablado(d)}, {x}" for x in a["dudas"][:2]]
        seguro += [f"{_hablado(d)}, {x}" for x in a["seguro"][:1]]
    if dudas or seguro:
        NOTA_LLUVIA[0] += (" CONTRASTE DE FUENTES (AEMET frente a los modelos europeo, francés, alemán y americano): "
                           + ("NO SE PONEN DE ACUERDO en: " + "; ".join(dudas[:4]) + ". " if dudas else "")
                           + ("COINCIDEN TODOS en: " + "; ".join(seguro[:2]) + ". " if seguro else "")
                           + "Si encaja, UNA frase natural en el bloque de ese día («ojo el jueves en Huelva: los "
                             "modelos no se ponen de acuerdo») o para reforzar («aquí no hay duda»). Sin tecnicismos.")


def _con_lluvia(capas: dict) -> dict:
    for d, capa in LLUVIA_DIA.items():
        capas[d] = _capa_despues(capas.get(d), capa, 1.5)
    return capas


def _capas_encima_dias() -> dict:
    out = {}
    for k in set(MAR_NIEVE) | set(AVISOS_DIA) | set(PREVS_DIA):
        ol, ni = MAR_NIEVE.get(k, ([], []))
        nb = nieblas_de(AVISOS_DIA.get(k))
        if k in AVISOS_BLOQUE:   # el bloque de avisos nunca vacío: fichas de cada aviso + heladas y rachas del día
            out[f"avisos_{k}"] = combinar_encima(capa_mar_nieve(ol, ni, nb) if (ol or ni or nb) else None,
                                                 capa_fichas(AVISOS_DIA.get(k), PREVS_DIA.get(k)))
        else:
            out_k = combinar_encima(capa_mar_nieve(ol, ni, nb) if (ol or ni or nb) else None,
                                    capa_tormentas(PREVS_DIA.get(k)))
            if out_k:
                out[k] = out_k
    return out


def _sin_bloques_vacios(orden, gg):
    """Si el guion no trae algún bloque de avisos, ese día va sin bloque (y sus avisos se ven en su mapa normal)."""
    faltan = [s_ for s_ in orden if s_.startswith("avisos_") and not (gg.get("segmentos") or {}).get(s_)]
    for s_ in faltan:
        k = s_[len("avisos_"):]
        if k in AVISOS_BLOQUE:
            AVISOS_BLOQUE.remove(k)
    return [s_ for s_ in orden if s_ not in faltan]


def _kwargs_avisos(fechas_dia: dict) -> dict:
    """Vista de España, sin tarjetas y con su etiqueta para cada bloque de avisos."""
    return {"vistas": {f"avisos_{k}": VISTA_GENERAL for k in AVISOS_BLOQUE},
            "sin": [f"avisos_{k}" for k in AVISOS_BLOQUE],
            "pills": {f"avisos_{k}": f"AVISOS · {fechas_dia[k]}" for k in AVISOS_BLOQUE}}


def _dato_real() -> str:
    """Lo medido tras el aviso naranja/rojo de anoche (si lo hubo), para una frase en la intro."""
    try:
        n = cumplido.nota()
    except Exception as e:  # noqa: BLE001
        log.warning("Dato real del aviso: %s", e)
        n = ""
    extra = f"\n\nADEMÁS, en la intro o en el bloque del primer día: {n}" if n else ""
    try:
        o = g.nota_olvidadas(ahora().date())
    except Exception:  # noqa: BLE001
        o = ""
    return extra + (f"\n\n{o}" if o else "") + AVISOS_TXT[0]


def _extra_por_region() -> dict:
    out = {}
    for c in EXTRA_SEMANA:
        out.setdefault(c["region"], []).append({k: v for k, v in c.items() if k != "region"})
    return out or {"aviso": "no disponibles"}


def _nota_dia(prev):
    return sum(c["tmax"] - c["lluvia"] / 6 - (6 if c["icono"] in ("lluvia", "tormenta", "nieve") else 0)
               for c in prev) / max(1, len(prev))


def guion_semana(prevs: dict, fechas: dict, factor: float, presenta: str, plantilla: bool) -> dict:
    orden = ["intro"] + [x for d in _dias() for x in ([f"avisos_{d}"] if d in AVISOS_BLOQUE else []) + [d]] \
        + ["general", "cierre"]
    # El primer día (mañana) hace de parte diario: bloque largo; los demás, más breves
    resto_dias = round(116 / (len(_dias()) - 1))   # ≈90 s en total: el vídeo estrella de la semana
    base = {"intro": 24, **{d: resto_dias for d in _dias()}, "general": 30, "cierre": 12}
    base[_dias()[0]] = 54
    for d in AVISOS_BLOQUE:   # lo de los avisos pasa del bloque del día a su bloque propio
        base[f"avisos_{d}"] = 20
        base[d] = max(16, base[d] - 14)
    palabras = {k: max(8, round(v * factor)) for k, v in base.items()}
    if not plantilla:
        try:
            datos = {f"{d} {fechas[d].day}": _resumen(prevs[d]) for d in _dias()}
            m = MODOS_SEMANA[MODO_SEMANA]
            gg = _claude_json(f"{MODO_SEMANA}-{ahora().date().isoformat()}", "19:50", PROMPT_SEMANA.format(promesa=_variedad_nota() + _prom.nota("semana", ahora().date()), presenta=presenta, datos=json.dumps(datos, ensure_ascii=False),
                                                   palabras=json.dumps(palabras), total=sum(palabras.values()),
                                                   cuando=m["cuando"], rango_txt=m["rango_txt"],
                                                   claves_dias=", ".join(f'"{d}": "..."' for d in orden[1:-2]),
                                                   primero=f"{_hablado(_dias()[0])} {fechas[_dias()[0]].day}",
                                                   extra=json.dumps(_extra_por_region(), ensure_ascii=False),
                                                   fiestas=(" ".join(notas_rango(fechas[_dias()[0]], fechas[_dias()[-1]])) or "(ninguno)")
                                                   + _dato_real() + NOTA_LLUVIA[0],
                                                   repetidas=", ".join(g.ciudades_repetidas(fechas[_dias()[0]],
                                                                                            prevs[_dias()[0]]))
                                                   or "(ninguna)"))
            orden = _sin_bloques_vacios(orden, gg)
            if all(gg["segmentos"].get(s) for s in orden):
                gg.update(origen="claude", orden=orden)
                return gg
        except Exception as e:  # noqa: BLE001
            log.warning("Guion de la semana con Claude falló: %s", e)
    if not plantilla and not os.environ.get("PERMITIR_PLANTILLA"):
        raise RuntimeError("Sin guion escrito ni API: no se publica la plantilla básica")
    notas = {d: _nota_dia(prevs[d]) for d in _dias()}
    mejor, peor = max(notas, key=notas.get), min(notas, key=notas.get)
    seg = {"intro": "¿Semana de paraguas o de chanclas? Te la cuento día a día, y al final, el mejor y el peor día."}
    for d in _dias():
        pr = prevs[d]
        llueve = [g._nombre(c) for c in pr if c["lluvia"] >= 50]
        seg[d] = (f"El {_hablado(d)}, " +
                  (f"lluvia en {' y '.join(llueve[:2])}" if llueve else "tiempo tranquilo en casi toda España") +
                  f", con máximas de hasta {max(c['tmax'] for c in pr)} grados.")
    seg["general"] = (f"Lo prometido: el mejor día, el {_hablado(mejor)}; y el peor, el "
                      f"{_hablado(peor)}. Organízate bien.")
    seg["cierre"] = "¿Qué día te toca mojarte? Cuéntamelo en comentarios y sígueme para el tiempo de cada día."
    return {"segmentos": seg, "orden": orden, "titular": MODOS_SEMANA[MODO_SEMANA]["titulo"],
            "caption": "Tu semana, día a día: ¿paraguas o chanclas? 👇", "origen": "plantilla"}


def caption_semana(prevs: dict, fechas: dict, gancho) -> str:
    from .descripcion import _estacion
    iconos = {"sol": "☀️", "sol_nubes": "🌤️", "nubes": "☁️", "lluvia": "🌧️", "chubascos": "🌦️", "tormenta": "⛈️",
              "nieve": "❄️", "niebla": "🌫️"}
    lineas = []
    for d in _dias():
        pr = prevs[d]
        dom = max(set(c["icono"] for c in pr), key=lambda i: sum(1 for c in pr if c["icono"] == i))
        llueve = [c["nombre"] for c in sorted(pr, key=lambda c: -c["lluvia"]) if c["lluvia"] >= 50][:2]
        lineas.append(f"{iconos.get(dom, '🌤️')} {NOMBRE_DIA[d].capitalize()} {fechas[d].day}: máx. "
                      f"{max(c['tmax'] for c in pr)}°" + (f" · lluvia en {', '.join(llueve)}" if llueve else ""))
    tags = ["#eltiempo", "#tiempomañana", "#tiemposemana", "#paraguasochanclas"]
    cab = ("El tiempo de la semana que viene en España 🇪🇸" if MODO_SEMANA == "semana"
           else "Lo que queda de semana y el finde en España 🇪🇸")
    return (f"{(gancho or 'Tu semana, día a día 👇').strip()}\n\n{cab}\n"
            + "\n".join(lineas) + "\n\n" + " ".join(tags))[:2200]


def la_semana(domingo: date, salida: Path, demo: bool = False) -> dict:
    from .fuentes import obtener_previsiones, previsiones_demo
    fechas = {d: domingo + timedelta(days=k + 1) for k, d in enumerate(_dias())}
    salida.mkdir(parents=True, exist_ok=True)
    trabajo = salida / "trabajo"
    trabajo.mkdir(exist_ok=True)
    prevs = {}
    if demo:
        base, _ = previsiones_demo()
        rnd = random.Random(5)
        for d in _dias():
            prevs[d] = copy.deepcopy(base)
            for c in prevs[d]:
                c["tmax"] += rnd.choice([-3, -1, 0, 2])
                c["lluvia"] = min(100, max(0, c["lluvia"] + rnd.choice([-20, 0, 30])))
    else:
        # Varios días vista: consenso de modelos de Open-Meteo (AEMET y Google solo se piden para el parte diario)
        guardadas = {k: os.environ.pop(k, None) for k in ("GOOGLE_WEATHER_API_KEY", "AEMET_API_KEY")}
        try:
            for d in _dias():
                prevs[d], _ = obtener_previsiones(fechas[d])
                from .fuentes import EXTRA
                EXTRAS_DIA[d] = list(EXTRA)   # otras ciudades de ese día: el mapa no se queda con huecos
                if d == _dias()[0]:  # otras ciudades para el bloque largo de mañana
                    EXTRA_SEMANA[:] = list(EXTRA)
        finally:
            for k, v in guardadas.items():
                if v:
                    os.environ[k] = v
    if not demo:
        PREVS_DIA.clear(); PREVS_DIA.update(prevs)
        _preparar_avisos({d: fechas[d] for d in _dias()})
        _preparar_lluvia(prevs, fechas)
        _contraste_dias(prevs)
    tipo_voz = os.environ.get("VOZ_TIPO") or "masculina"   # vídeos importantes: voz masculina
    global VOZ_USADA
    VOZ_USADA = tipo_voz
    voz.elegir_voz(VOCES[tipo_voz])
    guion, plan, total, trozos, motor = locutar(
        lambda f, pl: guion_semana(prevs, fechas, f, VOCES[tipo_voz]["presenta"], pl), trabajo, tipo_voz, demo)
    todos = [c for d in _dias() for c in prevs[d]]
    extremos = {"calor": max(todos, key=lambda c: c["tmax"]), "frio": min(todos, key=lambda c: c["tmin"])}
    lun, vie = fechas[_dias()[0]], fechas[_dias()[-1]]
    rango = f"{lun.day} {MESES_CORTOS[lun.month - 1]} · {vie.day} {MESES_CORTOS[vie.month - 1]}"
    notas = {d: _nota_dia(prevs[d]) for d in _dias()}
    mejor = max(notas, key=notas.get)
    sat = None
    if not demo:  # el vídeo semanal también enseña el satélite si mañana viene algo gordo
        try:
            from . import satelite
            toca, motivo = satelite.merece_satelite(fechas[_dias()[0]])
            if toca:
                sat, info_sat = satelite.preparar(fechas[_dias()[0]])
                log.info("Satélite en el vídeo semanal (%s): %s", motivo, info_sat)
        except Exception as e:  # noqa: BLE001
            log.warning("Sin satélite: %s", e)
    PREVS_DIA.clear(); PREVS_DIA.update(prevs)
    BARRA[0] = list(_dias())
    primero = _dias()[0]
    # todos los días con las ciudades extra para rellenar huecos (Asturias, León, Ourense, La Mancha...)
    mapa_dias = {d: g.prev_para_mapa(prevs[d], [guion["segmentos"].get(d, "")], EXTRAS_DIA.get(d) or EXTRA_SEMANA)
                 for d in _dias()}
    # Cada día, ciudades distintas en el mapa (las fijas y las que nombra el guion salen siempre)
    for k_, d_ in enumerate(_dias()):
        txt_ = guion["segmentos"].get(d_, "")
        for c_ in mapa_dias[d_]:
            c_["_turno"] = (k_, len(_dias()))
            c_["_fija"] = c_["nombre"].replace("S.C. Tenerife", "Santa Cruz de Tenerife") in txt_   # la nombra la voz
    kwargs = {
        "satelite": sat,
        "capas_fondo": _con_lluvia(_capas_dias()), "capas_encima": _capas_encima_dias(), "barra_dias": BARRA[0],
        # «mejor y peor día» y despedida: también con las ciudades extra (antes salía el mapa pelado, con huecos)
        "datos_seg": {**mapa_dias, "intro": [], "general": mapa_dias[mejor], "cierre": mapa_dias[mejor]},
        "vistas": _kwargs_avisos({d: "" for d in _dias()})["vistas"],
        "sin_marcadores": _kwargs_avisos({d: "" for d in _dias()})["sin"],
        "pills": {**_kwargs_avisos({d: f"{NOMBRE_DIA[d]} {fechas[d].day}" for d in _dias()})["pills"],
                  **{d: f"{NOMBRE_DIA[d]} {fechas[d].day}" for d in _dias()},
                  "general": "EL MEJOR Y EL PEOR DÍA", "cierre": "¡FELIZ SEMANA!" if MODO_SEMANA == "semana" else "¡BUEN FINDE!",
                  "promesa": _prom.pill("semana", ahora().date())},
        # Portada reconocible en el perfil: fondo granate, borde dorado y la tira de días con su icono y máxima
        "dias_portada": [(NOMBRE_DIA[d][:3].upper(), max(set(c["icono"] for c in prevs[d]),
                                                         key=lambda i, pr=prevs[d]: sum(1 for c in pr if c["icono"] == i)),
                          max(c["tmax"] for c in prevs[d])) for d in _dias()],
        "portada_txt": (MODOS_SEMANA[MODO_SEMANA]["titulo"], MODOS_SEMANA[MODO_SEMANA]["subtitulo"], rango,
                        ((f"MEJOR DÍA: {NOMBRE_DIA[mejor]}", (255, 196, 45)),
                         (f"MÁX {extremos['calor']['tmax']}° · MÍN {extremos['frio']['tmin']}°", (140, 205, 255)))),
    }
    video = _producir(f"{MODOS_SEMANA[MODO_SEMANA]['archivo']}_{lun.isoformat()}", guion, plan, total, trozos, kwargs,
                      prevs[_dias()[0]], extremos,
                      (f"DEL {lun.day} AL {vie.day} DE {MESES_LARGOS[vie.month - 1]}" if lun.month == vie.month
                       else ("SEMANA " if MODO_SEMANA == "semana" else "HASTA EL DOMINGO ") + rango), salida, trabajo)
    caption = caption_semana(prevs, fechas, guion.get("caption") if guion.get("origen") == "claude" else None)
    return {"tipo": MODO_SEMANA, "fecha": domingo.isoformat(), "video": str(video), "caption": caption,
            "titular": guion.get("titular"), "motor_voz": motor, "origen_guion": guion.get("origen"),
            "duracion": round(voz.duracion(video), 2), "guion": guion["segmentos"]}


# ================================================================ avisos de AEMET
NS = {"c": "urn:oasis:names:tc:emergency:cap:1.2"}
NIVELES = {"amarillo": 1, "naranja": 2, "rojo": 3}
COLOR_NIVEL = {"amarillo": (255, 205, 40), "naranja": (255, 140, 0), "rojo": (230, 30, 40)}


def descargar_avisos(clave: str) -> list[dict]:
    from .fuentes import AEMET_BASE
    r = requests.get(f"{AEMET_BASE}/avisos_cap/ultimoelaborado/area/esp", headers={"api_key": clave}, timeout=30)
    meta = r.json()
    if meta.get("estado") != 200:
        raise RuntimeError(f"AEMET avisos: {meta.get('descripcion')}")
    contenido = requests.get(meta["datos"], timeout=60).content
    avisos = []
    with tarfile.open(fileobj=io.BytesIO(contenido)) as tar:
        for m in tar.getmembers():
            if not m.isfile() or not m.name.endswith(".xml"):
                continue
            try:
                raiz = ET.fromstring(tar.extractfile(m).read())
            except ET.ParseError:
                continue
            avisos.extend(_parsear_cap(raiz))
    return avisos


def _parsear_cap(raiz) -> list[dict]:
    out = []
    for info in raiz.findall("c:info", NS):
        if info.findtext("c:language", namespaces=NS) != "es-ES":
            continue
        params = {p.findtext("c:valueName", namespaces=NS): p.findtext("c:value", namespaces=NS)
                  for p in info.findall("c:parameter", NS)}
        nivel = (params.get("AEMET-Meteoalerta nivel") or "").lower()
        if nivel not in NIVELES:
            continue
        evento = info.findtext("c:event", namespaces=NS) or ""
        m = re.match(r"Aviso de (.+?) de nivel", evento)
        for area in info.findall("c:area", NS):
            poligono = []
            for txt in (area.findtext("c:polygon", namespaces=NS) or "").split():
                try:
                    la, lo = txt.split(",")
                    poligono.append((float(lo), float(la)))
                except ValueError:
                    pass
            out.append({"nivel": nivel, "fenomeno": m.group(1) if m else evento,
                        "zona": area.findtext("c:areaDesc", namespaces=NS) or "",
                        "inicio": info.findtext("c:onset", namespaces=NS), "fin": info.findtext("c:expires", namespaces=NS),
                        "descripcion": (info.findtext("c:description", namespaces=NS) or "").strip(),
                        "instruccion": (info.findtext("c:instruction", namespaces=NS) or "").strip(),
                        "probabilidad": params.get("AEMET-Meteoalerta probabilidad"), "poligono": poligono})
    return out


PROV_SIN_CIUDAD: set = set()   # provincias usadas como nombre de un aviso rojo sin ciudades grandes


def _provincia_de(a: dict) -> str:
    """Provincia en la que cae (el centro de) la zona del aviso; si no se sabe, el nombre de la zona."""
    pol = a.get("poligono") or []
    if pol:
        lo = sum(p[0] for p in pol) / len(pol)
        la = sum(p[1] for p in pol) / len(pol)
        try:
            from . import mapa as mapa_
            for pr_ in mapa_.provincias():
                if any(_dentro(lo, la, anillo) for anillo in pr_["anillos"] if anillo):
                    return pr_["nombre"]
        except Exception:  # noqa: BLE001
            pass
    return a.get("zona", "")


def avisos_relevantes(avisos: list[dict], momento: datetime, horas: int = 12) -> list[dict]:
    """Avisos NARANJAS y ROJOS vigentes o que empiezan en las próximas `horas` y que afectan a alguna población de más
    de 100.000 habitantes (su ubicación cae dentro del polígono oficial de la zona). Los ROJOS, siempre."""
    from .poblaciones import afectadas
    out = []
    for a in avisos:
        if NIVELES.get(a["nivel"], 0) < 2:
            continue
        try:
            ini, fin = datetime.fromisoformat(a["inicio"]), datetime.fromisoformat(a["fin"])
        except (TypeError, ValueError):
            continue
        # los rojos, con más antelación (36 h): el de Ávila y Cáceres del martes empezaba de madrugada/mañana
        # ADELANTAR_HORAS: a mano («avisos publicar adelantar»), para avisos que empiezan de aquí a un par de días
        antes = int(os.environ.get("ADELANTAR_HORAS") or 0)
        if not (fin > momento and ini < momento + timedelta(hours=max(36 if a["nivel"] == "rojo" else horas, antes))):
            continue
        ciudades = afectadas([a.get("poligono") or []], a.get("zona", ""))
        if not ciudades and a["nivel"] == "rojo":
            # aviso ROJO: vídeo siempre, aunque no haya ciudades grandes (9/11: sur de Ávila y norte de Cáceres);
            # se nombra la provincia donde cae la zona
            ciudades = [_provincia_de(a)]
            PROV_SIN_CIUDAD.add(ciudades[0])   # OJO: es la provincia, no su capital (la capital NO está en la zona)
        if ciudades:
            out.append({**a, "ciudades": ciudades})
    # El mismo aviso (fenómeno y nivel) en otras zonas sin ciudades grandes también entra: si el naranja por lluvias
    # es en Tenerife, La Palma, La Gomera y El Hierro, el vídeo no puede hablar solo de Tenerife
    claves = {(a["fenomeno"], a["nivel"]) for a in out}
    ya = {id(a) for a in avisos if any(a.get("zona") == o.get("zona") and a["fenomeno"] == o["fenomeno"]
                                      and a["nivel"] == o["nivel"] for o in out)}
    for a in avisos:
        if id(a) in ya or (a["fenomeno"], a["nivel"]) not in claves:
            continue
        try:
            ini, fin = datetime.fromisoformat(a["inicio"]), datetime.fromisoformat(a["fin"])
        except (TypeError, ValueError):
            continue
        # las demás zonas con ese aviso en las próximas 24 h (el de Gran Canaria empezaba a las 12:00 y el vídeo de
        # la medianoche lo dejó fuera)
        if fin > momento and ini < momento + timedelta(hours=max(horas, 24, int(os.environ.get("ADELANTAR_HORAS") or 0))):
            out.append({**a, "ciudades": []})
    return out


NARANJAS_CONTEXTO: list = []   # en el vídeo del ROJO: los naranjas del mismo fenómeno también se pintan y se nombran
AMARILLOS: list = []    # avisos amarillos del mismo fenómeno en la misma zona (Lanzarote y Fuerteventura, 8/11)
AMPLIACION: list = []   # sitios nuevos cuando AEMET amplía un aviso ya publicado hoy
YA_AVISADO: list = []   # en una ampliación: lo que sigue en vigor y ya se contó (se pinta y se menciona por encima)


def _partir_ampliacion(grupos, ya: set):
    """En una ampliación, separa lo NUEVO (el vídeo va de eso) de lo que ya se contó en un vídeo anterior."""
    def visto(z):
        corto = z.split(" - ")[-1]
        return z in ya or corto in ya or any(corto in y for y in ya)
    nuevos, viejos = [], []
    for gr in grupos:
        zp = gr.get("zona_poligono") or list(zip(gr.get("zonas") or [], gr["poligonos"]))
        if not zp or len(zp) != len(gr["poligonos"]):
            nuevos.append(gr)
            continue
        for destino, pares in ((nuevos, [t for t in zp if not visto(t[0])]), (viejos, [t for t in zp if visto(t[0])])):
            if pares:
                zonas = list(dict.fromkeys(z for z, _ in pares))
                destino.append({**gr, "zonas": zonas, "poligonos": [p for _, p in pares], "zona_poligono": pares,
                                "ciudades": [c for c in (gr.get("ciudades") or []) if (c in ya) == (destino is viejos)]})
    return (nuevos, viejos) if nuevos else (grupos, [])


CAMBIOS_YA_AVISADO: list = []   # qué ha cambiado (o no) en lo ya contado, comparando con lo publicado


def _comparar_ya_avisado(viejos, previos_json: list) -> list[str]:
    """Compara lo que sigue en vigor con lo que se publicó (nivel, horas y cifras de AEMET). Devuelve una línea por
    aviso: «sin cambios (…)» o «HA CAMBIADO: …», para que el guion lo resuma o cuente la novedad."""
    out = []
    for gr in viejos:
        zonas = ", ".join(sitios_aviso(gr))
        antes = next((x for x in reversed(previos_json)
                      if x.get("fenomeno", "").lower() == gr["fenomeno"].lower()
                      and set(x.get("zonas") or []) & {z.split(" - ")[-1] for z in gr["zonas"]} | (
                          set(x.get("zonas") or []) & set(gr["zonas"]))), None)
        cifra = (gr.get("descripcion") or "").strip()
        if antes is None:
            out.append(f"{gr['nivel']} en {zonas}: {cifra}")
            continue
        cambios = []
        if antes.get("nivel") != gr["nivel"]:
            cambios.append(f"el nivel pasa de {antes.get('nivel')} a {gr['nivel']}")
        if (antes.get("descripcion") or "").strip() != cifra and cifra:
            cambios.append(f"la cifra de AEMET cambia de «{(antes.get('descripcion') or '').strip()}» a «{cifra}»")
        if (antes.get("fin") or "")[:16] != (gr.get("fin") or "")[:16]:
            cambios.append(f"ahora dura hasta {_hora_legible(gr['fin']) if gr.get('fin') else '?'} "
                           f"(antes, hasta {_hora_legible(antes['fin']) if antes.get('fin') else '?'})")
        out.append(f"{gr['nivel']} en {zonas}: " + ("HA CAMBIADO: " + "; ".join(cambios) if cambios
                                                     else f"sin cambios ({cifra or 'mismas cifras'}; mismas horas)"))
    return out


def _centro(gr):
    pts = [p for pol in gr["poligonos"] for p in pol]
    return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)


def _cerca(a, b, dist: float = 3.5) -> bool:
    (x0, y0), (x1, y1) = _centro(a), _centro(b)
    return math.hypot((x0 - x1) * 0.77, y0 - y1) <= dist
ISLAS = ["Tenerife", "Gran Canaria", "Lanzarote", "Fuerteventura", "La Palma", "La Gomera", "El Hierro"]


def islas_de(zonas) -> list[str]:
    """Islas canarias que aparecen en los nombres de zona de AEMET («Este, sur y oeste de La Palma»...)."""
    t = " | ".join(zonas).lower()
    return [i for i in ISLAS if i.lower() in t or (i == "La Gomera" and "gomera" in t) or (i == "El Hierro" and "hierro" in t)]


def agrupar(avisos: list[dict]) -> list[dict]:
    grupos = {}
    for a in avisos:
        k = (a["fenomeno"], a["nivel"])
        gr = grupos.setdefault(k, {"fenomeno": a["fenomeno"], "nivel": a["nivel"], "zonas": [], "inicio": a["inicio"],
                                   "fin": a["fin"], "descripcion": a["descripcion"], "instruccion": a["instruccion"],
                                   "poligonos": [], "ciudades": [], "descripciones": []})
        if a.get("descripcion") and a["descripcion"] not in gr["descripciones"]:
            gr["descripciones"].append(a["descripcion"])
        for c in a.get("ciudades", []):
            if c not in gr["ciudades"]:
                gr["ciudades"].append(c)
        if a["zona"] not in gr["zonas"]:
            gr["zonas"].append(a["zona"])
        for isla in islas_de([a["zona"]]):   # en Canarias, las islas también cuentan como «sitios»
            if isla not in gr["ciudades"] and not (isla == "Tenerife" and any("Tenerife" in c for c in gr["ciudades"])) \
                    and not (isla == "Gran Canaria" and any("Gran Canaria" in c for c in gr["ciudades"])):
                gr["ciudades"].append(isla)
        gr["inicio"], gr["fin"] = min(gr["inicio"], a["inicio"]), max(gr["fin"], a["fin"])
        if a["poligono"]:
            gr["poligonos"].append(a["poligono"])
            gr.setdefault("zona_poligono", []).append((a["zona"], a["poligono"]))
        if a.get("descripcion"):   # la cifra oficial de cada zona (rachas, litros, olas…), para rotularla en el mapa
            gr.setdefault("zona_dato", {})[a["zona"]] = a["descripcion"]
    return sorted(grupos.values(), key=lambda gr: (-NIVELES[gr["nivel"]], -len(gr.get("ciudades", [])),
                                                   -len(gr["zonas"])))


def firma(grupos) -> str:
    return "|".join(sorted(f"{gr['nivel']}:{gr['fenomeno']}:{len(gr['zonas'])}" for gr in grupos))


def _vista_zonas(grupos):
    pts = [p for gr in grupos for pol in gr["poligonos"] for p in pol]
    if not pts or any(la < 30 for _, la in pts):
        return VISTA_GENERAL  # incluye Canarias (se dibujan en su recuadro)
    lo0, lo1 = min(p[0] for p in pts), max(p[0] for p in pts)
    la0, la1 = min(p[1] for p in pts), max(p[1] for p in pts)
    clon, clat = (lo0 + lo1) / 2, (la0 + la1) / 2
    dlon, dlat = max(lo1 - lo0 + 1.5, 4.5), max(la1 - la0 + 1.2, 3.4)
    return (clon - dlon / 2, clon + dlon / 2, clat - dlat / 2, clat + dlat / 2)


CAJA_ISLA = {"Tenerife": (-16.93, -16.12, 28.0, 28.59), "Gran Canaria": (-15.84, -15.36, 27.73, 28.18),
             "La Palma": (-18.01, -17.72, 28.45, 28.86), "La Gomera": (-17.35, -17.09, 28.01, 28.22),
             "El Hierro": (-18.17, -17.87, 27.63, 27.86), "Lanzarote": (-13.88, -13.41, 28.84, 29.24),
             "Fuerteventura": (-14.52, -13.82, 28.04, 28.76)}


def _encuadre(lo0, lo1, la0, la1, canaria, margen=(0.18, 0.14), minimo=(1.1, 0.8)):
    from .mapa import lonlat_mapa
    lo0, la0 = lonlat_mapa(lo0, la0, canaria)
    lo1, la1 = lonlat_mapa(lo1, la1, canaria)
    clon, clat = (lo0 + lo1) / 2, (la0 + la1) / 2
    dlon, dlat = max(lo1 - lo0 + 2 * margen[0], minimo[0]), max(la1 - la0 + 2 * margen[1], minimo[1])
    return (clon - dlon / 2, clon + dlon / 2, clat - dlat / 2, clat + dlat / 2)


RACIMOS_AVISO: list = [[]]   # zonas distantes del aviso (cada una con su zoom: «zonas», «zonas2», «zonas3»)


def agrupar_lejanos(grupos, dist: float = 3.5, maximo: int = 3) -> list[list[dict]]:
    """Separa los avisos en zonas distantes (la península y Canarias, Galicia y Murcia…): cada una tendrá su propio
    zoom cuando se hable de ella. Devuelve grupos de avisos (con sus zonas y polígonos), lo más grave primero."""
    piezas = []
    for gr in grupos:
        zp = gr.get("zona_poligono") or [(z, p) for z, p in zip(gr.get("zonas") or [], gr["poligonos"])]
        if not zp:
            zp = [(", ".join(gr.get("zonas") or []), p) for p in gr["poligonos"]]
        for z, pol in zp:
            if not pol:
                continue
            lo = sum(p[0] for p in pol) / len(pol)
            la = sum(p[1] for p in pol) / len(pol)
            piezas.append((gr, z, pol, lo, la))
    racimos: list[list] = []
    for pz in piezas:
        cerca = [r for r in racimos if any(math.hypot((pz[3] - o[3]) * 0.77, pz[4] - o[4]) <= dist for o in r)]
        if cerca:
            base = cerca[0]
            for r in cerca[1:]:
                base += r
                racimos.remove(r)
            base.append(pz)
        else:
            racimos.append([pz])
    out = []
    for r in racimos:
        por = {}
        for gr, z, pol, _, _ in r:
            k = (gr["fenomeno"], gr["nivel"])
            if k not in por:
                por[k] = {**gr, "zonas": [], "poligonos": [], "zona_poligono": [], "ciudades": []}
            if z and z not in por[k]["zonas"]:
                por[k]["zonas"].append(z)
            por[k]["poligonos"].append(pol)
            por[k]["zona_poligono"].append((z, pol))
        for k, g_ in por.items():   # ciudades del grupo original que caen en este racimo
            orig = next(gr for gr, *_ in r if (gr["fenomeno"], gr["nivel"]) == k)
            g_["ciudades"] = [c for c in (orig.get("ciudades") or [])
                              if any(c.lower() in z.lower() for z in g_["zonas"])] or \
                ([] if len(racimos) > 1 else list(orig.get("ciudades") or []))
        out.append(list(por.values()))
    out.sort(key=lambda r: (-max(NIVELES.get(g_["nivel"], 0) for g_ in r), -sum(len(g_["zonas"]) for g_ in r)))
    return out[:maximo]


def _zona_zoom(grupos):
    """Encuadre ajustado a la zona con aviso (también en Canarias, sobre su recuadro). En Canarias se usa la tierra de
    las islas afectadas: los polígonos de AEMET de costa se meten mucho en el mar y el zoom quedaba lejos."""
    pts = [p for gr in grupos for pol in gr["poligonos"] for p in pol]
    if not pts:
        return VISTA_GENERAL
    can = [la < 30 for _, la in pts]
    if any(can) and not all(can):
        return VISTA_GENERAL   # península y Canarias a la vez: el mapa entero
    if all(can):
        # todas las islas (también las que no tienen aviso): la gente se sitúa y se ve el archipiélago entero
        cajas = list(CAJA_ISLA.values())
        if cajas:
            return _encuadre(min(c[0] for c in cajas), max(c[1] for c in cajas), min(c[2] for c in cajas),
                             max(c[3] for c in cajas), True, margen=(0.12, 0.25))
    # Península: la zona con aviso y las colindantes alrededor, para ver si la lluvia (o lo que sea) también les llega
    v = _encuadre(min(p[0] for p in pts), max(p[0] for p in pts), min(p[1] for p in pts),
                  max(p[1] for p in pts), False, margen=(0.9, 0.7), minimo=(3.0, 2.3))
    try:
        return _despejar_arriba(v)
    except Exception as e:  # noqa: BLE001
        log.warning("No se pudo despejar la esquina de los rótulos: %s", e)
        return v


def _despejar_arriba(v, alto_px: int = 266, ancho_px: int = 650):
    """En las vistas amplias (media España o más), baja el mapa lo justo (y, si hace falta, lo aleja un poco) para que
    los rótulos de arriba a la izquierda («AVISO NARANJA · VIENTOS», el marcador de litros) caigan sobre el mar y no
    tapen Galicia. Con zoom a una comarca no cambia nada: ahí hay tierra por todas partes."""
    from .mapa import Proyeccion, provincias
    tierra = [p for pv in provincias() for a in pv["anillos"] for p in a if 35.9 <= p[1] and p[0] > -9.6]
    if not tierra:
        return v
    pr0 = Proyeccion(v, ANCHO, MAPA_H)
    if MAPA_H / pr0.s < 6.5:
        return v   # zoom a una zona: hay tierra por todas partes, no hay mar al que mover los rótulos
    cx, cy = (v[0] + v[1]) / 2, (v[2] + v[3]) / 2
    for n in range(10):
        f_ = 1.0 + 0.04 * n
        w = (cx - (v[1] - v[0]) / 2 * f_, cx + (v[1] - v[0]) / 2 * f_, cy - (v[3] - v[2]) / 2 * f_, cy + (v[3] - v[2]) / 2 * f_)
        pr = Proyeccion(w, ANCHO, MAPA_H)
        en = [pr(lo, la) for lo, la in tierra]
        tapada = [y for x, y in en if 0 <= x < ancho_px and 0 <= y < alto_px]
        if not tapada:
            return w if n else v
        hueco = MAPA_H - 100 - max(y for _, y in en)   # sitio libre por abajo (sobre la leyenda)
        falta = alto_px - min(tapada)
        if falta <= hueco or n == 9:
            d = max(0.0, min(falta, hueco)) / pr.s
            return (w[0], w[1], w[2] + d, w[3] + d)
    return v


def _visible(z, margen=0.35):
    """Lo que de verdad se ve en pantalla con la vista z (el mapa es casi cuadrado: se ve más que la caja)."""
    from .mapa import K
    ancho, alto = ANCHO, MAPA_H
    dx, dy = (z[1] - z[0]) * K, (z[3] - z[2])
    s = min((ancho - 80) / dx, (alto - 80) / dy)
    cx, cy = (z[0] + z[1]) / 2, (z[2] + z[3]) / 2
    hx, hy = ancho / 2 / (K * s), alto / 2 / s
    return cx - hx - margen, cx + hx + margen, cy - hy - margen, cy + hy + margen


def _campo_aviso(grupos, hoy: date):
    """Lluvia del aviso (si es por lluvia o tormentas), hora a hora en una rejilla fina: el acumulado durante el aviso
    con su máximo por sitio, y la evolución por horas con la hora de más intensidad en cada sitio.
    Devuelve (campos acumulados, máximos por sitio, horario) o None."""
    if not any(("lluvia" in x["fenomeno"].lower() or "tormenta" in x["fenomeno"].lower()) for x in grupos):
        return None
    from . import campos
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Madrid")
    try:
        t_ini = max(min(datetime.fromisoformat(x["inicio"]) for x in grupos).astimezone(tz),
                    datetime.now(tz).replace(minute=0, second=0, microsecond=0))
        t_fin = min(max(datetime.fromisoformat(x["fin"]) for x in grupos).astimezone(tz), t_ini + timedelta(hours=48))
        pts = [p for x in grupos for pol in x["poligonos"] for p in pol]
        canaria = bool(pts) and all(la < 30 for _, la in pts)
        if canaria:
            caja, cajas = campos.CANARIAS_FINA, CAJA_ISLA
        else:
            # la rejilla cubre todo lo que se ve en el zoom (zona con aviso y colindantes) y un poco más
            # toda la pantalla, sin recuadro: la rejilla cubre lo que se ve con el zoom y un poco más
            lo0, lo1, la0, la1 = _visible(_zona_zoom(grupos))
            area = (lo1 - lo0) * (la1 - la0)
            paso = max(0.1, round(math.sqrt(area / 1500) / 0.05) * 0.05)   # ≤ ~1500 puntos (tiempo de descarga)
            caja = (lo0, lo1, la0, la1, paso)
            cajas = {}
            for x in grupos:
                for z, pol in x.get("zona_poligono") or []:
                    cajas[z.split(" - ")[-1]] = (min(p[0] for p in pol), max(p[0] for p in pol),
                                                 min(p[1] for p in pol), max(p[1] for p in pol))
        lons, lats, horas, cubo = campos.lluvia_horaria(t_ini.date(), caja, t_fin.date())
        sel = [k for k, h in enumerate(horas)
               if t_ini.replace(tzinfo=None) <= datetime.fromisoformat(h) <= t_fin.replace(tzinfo=None)]
        if not sel:
            return None
        horas, cubo = [horas[k] for k in sel], cubo[sel]
        acum = cubo.sum(axis=0)
        stats = campos.maximos(lons, lats, acum, cajas)
        stats = dict(sorted(((k, v) for k, v in stats.items() if v >= 1), key=lambda t: -t[1])[:7])
        if not canaria:   # provincias colindantes que se ven en el zoom: ¿les llega también?
            from . import mapa as mapa_
            z = _zona_zoom(grupos)
            vecinas = {}
            for pv in mapa_.provincias():
                anillos = [a for a in pv["anillos"] if a and a[0][1] >= 30]
                if not anillos:
                    continue
                bx = (min(p[0] for a in anillos for p in a), max(p[0] for a in anillos for p in a),
                      min(p[1] for a in anillos for p in a), max(p[1] for a in anillos for p in a))
                if bx[0] < z[1] and bx[1] > z[0] and bx[2] < z[3] and bx[3] > z[2]:
                    vecinas[pv["nombre"].split("/")[-1]] = (max(bx[0], z[0]), min(bx[1], z[1]),
                                                           max(bx[2], z[2]), min(bx[3], z[3]))
            vec = campos.maximos(lons, lats, acum, vecinas)
            COLINDANTES[:] = [(k, v) for k, v in sorted(vec.items(), key=lambda t: -t[1]) if v >= 15][:6]
        pic = campos.picos(lons, lats, horas, cubo, {k: cajas[k] for k in stats if k in cajas})
        cajas_z = {k: cajas[k] for k in stats if k in cajas}
        horario = {"lons": lons, "lats": lats, "horas": horas, "cubo": cubo, "canaria": canaria, "picos": pic,
                   "cajas": cajas_z, "acumulado": campos.acumulado_por_zona(lons, lats, horas, cubo, cajas_z)}
        return [(lons, lats, acum, canaria)], stats, horario
    except Exception as e:  # noqa: BLE001
        log.warning("Mapa de lluvia del aviso no disponible: %s", e)
        return None


def _hora_legible(iso: str) -> str:
    t = datetime.fromisoformat(iso)
    dias = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    franja = "de madrugada" if t.hour < 7 else "por la mañana" if t.hour < 13 else "por la tarde" if t.hour < 21 \
        else "por la noche"
    return f"{dias[t.weekday()]} {franja} (hacia las {t.hour})"


def _zona_cerca(grupos, nucleos):
    """Segundo zoom, más cerca: los núcleos más poblados afectados (si la zona es grande)."""
    ancho = _zona_zoom(grupos)
    if ancho[1] - ancho[0] < 2.2 or len(nucleos) < 2:
        return ancho
    top = sorted(nucleos, key=lambda c: -c["poblacion"])[:3]
    can = top[0]["lat"] < 30
    top = [c for c in top if (c["lat"] < 30) == can]
    # que no se aleje demasiado: los que estén a menos de 1,6° del mayor
    top = [c for c in top if abs(c["lon"] - top[0]["lon"]) < 1.6 and abs(c["lat"] - top[0]["lat"]) < 1.2]
    return _encuadre(min(c["lon"] for c in top), max(c["lon"] for c in top), min(c["lat"] for c in top),
                     max(c["lat"] for c in top), can, margen=(0.35, 0.3), minimo=(1.2, 0.9))


def marcar_tormentas(prev, grupos):
    """Las ciudades dentro (o a un paso) de una zona con aviso por tormentas llevan el icono de tormenta, aunque la
    previsión diga solo lluvia (en Huelva había aviso por tormentas y salía la animación de lluvia)."""
    pols = [pol for gr in grupos or [] if "tormenta" in gr["fenomeno"].lower() for pol in gr.get("poligonos") or []]
    if not pols:
        return
    for c in prev or []:
        la, lo = c.get("lat"), c.get("lon")
        if la is None or lo is None:
            continue
        if any(_dentro(lo + dx, la + dy, pol) for pol in pols
               for dx, dy in ((0, 0), (0.12, 0), (-0.12, 0), (0, 0.1), (0, -0.1))):
            if c.get("icono") != "tormenta":
                log.info("%s: icono de tormenta (aviso por tormentas)", c.get("nombre"))
            c["icono"] = "tormenta"


def _dentro(x, y, pol) -> bool:
    dentro = False
    for (x1, y1), (x2, y2) in zip(pol, pol[1:] + pol[:1]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            dentro = not dentro
    return dentro


def nucleos_afectados(grupos, n: int = 7) -> list[dict]:
    """Los núcleos de población más grandes dentro de las zonas con aviso (GeoNames)."""
    try:
        nucleos = json.loads((RAIZ / "assets" / "nucleos.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    pols = [pol for gr in grupos for pol in gr["poligonos"]]
    dentro = [(nombre, la, lo, pob, [i for i, pol in enumerate(pols) if _dentro(lo, la, pol)])
              for nombre, la, lo, pob in nucleos]   # ya vienen de más a menos habitantes
    dentro = [x for x in dentro if x[4]]
    out = []

    def poner(nombre, la, lo, pob):
        if any(o["nombre"] == nombre or math.hypot(la - o["lat"], (lo - o["lon"]) * math.cos(math.radians(la))) < 0.05
               for o in out):
            return   # «Realejo Alto» junto a «Los Realejos»: uno basta
        out.append({"nombre": nombre, "lat": la, "lon": lo, "poblacion": pob})

    # primero el más grande de cada zona (para que salga también San Sebastián de La Gomera), luego por tamaño
    for i in range(len(pols)):
        mayor = next((x for x in dentro if i in x[4]), None)
        if mayor:
            poner(*mayor[:4])
    out.sort(key=lambda o: -o["poblacion"])
    out = out[:n]
    for x in dentro:
        if len(out) >= n:
            break
        poner(*x[:4])
    return out


COLOR_NUCLEO = {"naranja": (255, 255, 255), "rojo": (255, 255, 255), "amarillo": (255, 201, 60),
                "referencia": (150, 165, 185)}


def nucleos_nombrados(texto: str, grupos) -> list[dict]:
    """Pueblos y ciudades que nombra el guion y se ven en el zoom: todos señalados en el mapa, con su nivel."""
    try:
        nucleos = json.loads((RAIZ / "assets" / "nucleos.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    t = " " + _norm_txt(texto) + " "
    # fuera los nombres de zona de AEMET: «Tajo y Alagón» no es el pueblo de Alagón (Zaragoza) ni «la Vera» es Vera
    # (Almería)
    for gr in list(grupos) + list(AMARILLOS):
        for z in list(gr.get("zonas") or []) + sitios_aviso(gr) if gr.get("zonas") else []:
            t = t.replace(_norm_txt(z), " ")
    for z in ("la vera", "tajo y alagon", "valle del jerte", "sierra de gata", "valle del ambroz", "sierra de gredos"):
        t = t.replace(z, " ")
    v = _visible(_zona_zoom(grupos), margen=-0.1)
    graves = [pol for gr in grupos for pol in gr["poligonos"]]
    amar = [pol for a in AMARILLOS for pol in (a.get("poligonos") or ([a["poligono"]] if a.get("poligono") else []))]
    out, vistos = [], set()
    for nombre, la, lo, pob in sorted(nucleos, key=lambda n: -n[3]):
        if nombre in vistos or not (v[0] < lo < v[1] and v[2] < la < v[3]):
            continue
        n = _norm_txt(nombre)
        if len(n) < 4 or not re.search(r"(?<![a-z])" + re.escape(n) + r"(?![a-z])", t):
            continue
        vistos.add(nombre)
        nivel = "naranja" if any(_dentro(lo, la, p) for p in graves) else \
            "amarillo" if any(_dentro(lo, la, p) for p in amar) else "referencia"
        if nivel != "naranja" and pob < 20000:
            continue   # un pueblo pequeño homónimo fuera de la zona: casi seguro que no es el que se nombra
        out.append({"nombre": nombre, "lat": la, "lon": lo, "poblacion": pob, "nivel": nivel})
    return out


def ciudades_zoom(grupos, amarillos, n_amarillo: int = 8, n_ref: int = 8) -> list[dict]:
    """Además de los pueblos con aviso naranja/rojo: las ciudades grandes con aviso amarillo que se ven en el zoom
    (punto amarillo) y algunas capitales sin aviso para situarse (punto gris)."""
    try:
        nucleos = json.loads((RAIZ / "assets" / "nucleos.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    pts = [p for gr in grupos for pol in gr["poligonos"] for p in pol]
    if not pts or all(la < 30 for _, la in pts):
        return []   # Canarias: ya salen todas las islas
    v = _visible(_zona_zoom(grupos), margen=-0.15)
    graves = [pol for gr in grupos for pol in gr["poligonos"]]
    amar = [pol for a in amarillos for pol in (a.get("poligonos") or ([a["poligono"]] if a.get("poligono") else []))]
    from .config import CIUDADES
    capitales = {c["nombre"] for c in CIUDADES}
    am, ref, vistos = [], [], []
    for nombre, la, lo, pob in nucleos:
        if not (v[0] < lo < v[1] and v[2] < la < v[3]):
            continue
        cerca = any(math.hypot(la - a, (lo - b) * 0.77) < 0.12 for a, b in vistos)
        vistos.append((la, lo))
        if cerca or any(_dentro(lo, la, pol) for pol in graves):
            continue   # barrios de una ciudad ya puesta («Ciudad Lineal» en Madrid) o ya en la zona naranja
        if pob >= 20000 and len(am) < n_amarillo and any(_dentro(lo, la, pol) for pol in amar):
            am.append({"nombre": nombre, "lat": la, "lon": lo, "poblacion": pob, "nivel": "amarillo"})
        elif nombre in capitales or pob >= 50000:   # capitales y ciudades principales
            ref.append({"nombre": nombre, "lat": la, "lon": lo, "poblacion": pob, "nivel": "referencia"})
    # de referencia: primero las capitales; las demás, solo si no están pegadas a otra ya puesta (nada de Móstoles y
    # Las Rozas junto a Madrid)
    elegidas = []
    for c in sorted(ref, key=lambda c: (c["nombre"] not in capitales, -c["poblacion"])):
        if len(elegidas) >= n_ref:
            break
        if all(math.hypot(c["lat"] - o["lat"], (c["lon"] - o["lon"]) * 0.77) >= 0.45 for o in elegidas + am):
            elegidas.append(c)
    return am + elegidas


def _caja_lista(grupos) -> list:
    """Hueco que ocupan arriba a la izquierda las etiquetas «AVISO NARANJA · LLUVIAS» (para no poner nombres encima)."""
    n = min(3, len(grupos))
    if not n:
        return []
    f = fuente("Black", 40)
    w = max(f.getlength(f"AVISO {g['nivel'].upper()} · {g['fenomeno'].upper()}") + 50 for g in grupos[:3])
    return [(30, MAPA_Y0 + 20, 50 + w, MAPA_Y0 + 30 + 78 * n)]


def _capa_nucleos(nucleos, color=(255, 255, 255), reservado=None):
    """Puntos y nombres de los núcleos afectados, apareciendo uno tras otro tras el zoom."""
    from .video import TRANSICION
    f = fuente("ExtraBold", 27)

    def dibujar(capa, pr, dt):
        d = ImageDraw.Draw(capa)
        puestas = list(reservado or [])   # nombres y puntos ya puestos (por orden de importancia)
        for k, c in enumerate(nucleos):
            s = min(1.0, max(0.0, (dt - TRANSICION - 0.15 - k * 0.25) / 0.3))
            col = COLOR_NUCLEO.get(c.get("nivel"), color)
            if s <= 0:
                continue
            x, y = pr.ciudad(c)
            y += MAPA_Y0
            if not (20 < x < ANCHO - 20 and MAPA_Y0 + 20 < y < MAPA_Y0 + MAPA_H - 20):
                continue
            punto = (x - 11, y - 11, x + 11, y + 11)
            if any(punto[0] < b[2] and punto[2] > b[0] and punto[1] < b[3] and punto[3] > b[1] for b in puestas):
                continue   # su punto quedaría debajo del nombre o el punto de otro más importante
            txt = c["nombre"]
            w, h = f.getlength(txt) + 24, 40
            cands = [(x + 16, y - h / 2), (x - 16 - w, y - h / 2), (x - w / 2, y - h - 14), (x - w / 2, y + 14)]
            if x < ANCHO / 2:   # hacia fuera de la zona: a la izquierda los de la izquierda (si no, arriba o abajo)
                cands = [cands[1], cands[2], cands[3], cands[0]]
            if pr.vista[1] - pr.vista[0] > 3.5:   # vista amplia (todas las Canarias): arriba o abajo, sobre el mar
                arriba, abajo = (x - w / 2, y - h - 14), (x - w / 2, y + 14)
                cands = ([arriba, abajo] if k % 2 == 0 else [abajo, arriba]) + cands
            for cx0, cy0 in cands:
                if abs(cx0 - (x - w / 2)) < 1:   # arriba/abajo: se desliza para no salirse por los lados
                    cx0 = min(max(cx0, 12), ANCHO - 12 - w)
                caja = (cx0, cy0, cx0 + w, cy0 + h)
                if caja[0] < 10 or caja[2] > ANCHO - 10:
                    continue
                if any(caja[0] < b[2] + 6 and caja[2] + 6 > b[0] and caja[1] < b[3] + 4 and caja[3] + 4 > b[1]
                       for b in puestas):
                    continue
                break
            else:
                continue
            puestas += [caja, punto]
            a = int(255 * s)
            pulso = 1 + 0.25 * math.sin(dt * 5 + k)
            r = 9 * pulso
            if c.get("nivel") != "referencia":   # las de referencia, sin pulso: no tienen aviso
                d.ellipse([x - r - 5, y - r - 5, x + r + 5, y + r + 5], outline=col + (int(a * 0.6),), width=3)
            d.ellipse([x - 8, y - 8, x + 8, y + 8], fill=col + (a,), outline=(8, 20, 45, a), width=3)
            d.rounded_rectangle(caja, radius=h / 2, fill=(8, 20, 45, int(225 * s)))
            d.text(((caja[0] + caja[2]) / 2, (caja[1] + caja[3]) / 2), txt, font=f, fill=(255, 255, 255, a),
                   anchor="mm")
    return dibujar


def _dato_corto(fen: str, desc: str) -> str:
    """«112 km/h», «60 l/m² en 12 h», «olas 5 m»: la cifra oficial de AEMET de una zona, en corto."""
    d = dato_aviso({"fenomeno": fen, "descripciones": [desc]}) if desc else ""
    for a, b in (("RACHAS DE ", ""), ("OLAS DE ", "olas "), (" METROS", " m"), (" HORAS", " h"), (" HORA", " h"),
                 (" EN ", " en "), ("L/M²", "l/m²"), ("KM/H", "km/h"), (" CM DE NIEVE", " cm"), ("HASTA ", ""),
                 ("MÍNIMAS DE ", "")):
        d = d.replace(a, b)
    return d


def _capa_datos(grupos, vista, nucleos=(), evitar=(), maximo: int = 6):
    """Datos sobre el mapa de las zonas: en cada sitio, el icono animado del fenómeno y su cifra (rachas en km/h,
    litros, olas…). Solo las más altas y bien repartidas, sin tapar las ciudades señaladas. Lleva .cajas (su sitio)."""
    from .mapa import Proyeccion, fase_de, icono, lonlat_mapa
    from .video import TRANSICION
    pr0 = Proyeccion(vista, ANCHO, MAPA_H)
    f = fuente("Black", 30)
    cand = []
    for gr in grupos:
        datos = gr.get("zona_dato") or {}
        for z, pol in gr.get("zona_poligono") or []:
            txt = _dato_corto(gr["fenomeno"], datos.get(z) or "") if pol else ""
            m = re.search(r"\d+", txt)
            if not m:
                continue
            lo, la = sum(q[0] for q in pol) / len(pol), sum(q[1] for q in pol) / len(pol)
            x, y = pr0(*lonlat_mapa(lo, la, la < 30))
            cand.append((NIVELES[gr["nivel"]], int(m.group()), x, y + MAPA_Y0, txt, gr))
    cand.sort(key=lambda c: (-c[0], -c[1]))
    ocupadas = list(evitar)
    for c in list(nucleos)[:14]:
        px, py = pr0.ciudad(c)
        ocupadas.append((px - 56, py + MAPA_Y0 - 26, px + 56, py + MAPA_Y0 + 26))
    fichas = []
    for niv, val, x, y, txt, gr in cand:
        if len(fichas) >= maximo:
            break
        if any(g_["fenomeno"] == gr["fenomeno"] and math.hypot(x - x_, y - y_) < 180 for x_, y_, _, _, g_, _ in fichas):
            continue   # ya hay una cifra de lo mismo al lado
        w, h = 62 + f.getlength(txt) + 22, 60
        for dx, dy in ((0, 0), (0, -64), (0, 64), (-120, 0), (120, 0), (-100, -64), (100, 64), (0, -125), (0, 125)):
            caja = (x + dx - w / 2, y + dy - h / 2, x + dx + w / 2, y + dy + h / 2)
            if caja[0] < 14 or caja[2] > ANCHO - 14 or caja[1] < MAPA_Y0 + 14 or caja[3] > MAPA_Y0 + MAPA_H - 30:
                continue
            if any(caja[0] < b[2] + 8 and caja[2] + 8 > b[0] and caja[1] < b[3] + 8 and caja[3] + 8 > b[1]
                   for b in ocupadas):
                continue
            fichas.append((x, y, caja, txt, gr, len(fichas)))
            ocupadas.append(caja)
            break

    def dibujar(capa, pr, dt):
        if tuple(pr.vista) != tuple(vista):
            return   # durante el zoom todavía no: aparecen con el plano ya quieto
        d = ImageDraw.Draw(capa)
        for _, _, caja, txt, gr, k in fichas:
            s_ = min(1.0, max(0.0, (dt - TRANSICION - 0.5 - k * 0.22) / 0.3))
            if s_ <= 0:
                continue
            a = int(255 * s_)
            col = COLOR_NIVEL[gr["nivel"]]
            d.rounded_rectangle(caja, radius=22, fill=(8, 20, 45, int(238 * s_)), outline=col + (a,), width=4)
            ic = icono(ICONO_AVISO.get(gr["fenomeno"].lower(), "lluvia"), 46, fase_de(dt, k * 0.37))
            if s_ < 1:
                ic = ic.copy()
                ic.putalpha(ic.getchannel("A").point(lambda v_: int(v_ * s_)))
            capa.alpha_composite(ic, (int(caja[0] + 10), int(caja[1] + 7)))
            d.text((caja[0] + 62, (caja[1] + caja[3]) / 2), txt, font=f, fill=(255, 255, 255, a), anchor="lm")
    dibujar.cajas = [c[2] for c in fichas]
    return dibujar


def _capa_despues(a, b, t_cambio: float, fundido: float = 0.8, sustituye: bool = False):
    """Dibuja «a» y, a partir de t_cambio (segundos dentro del bloque), funde «b» encima. Con sustituye=True, «a» se
    va al entrar «b», y «b» empieza su propio reloj en ese momento (si es una animación, arranca ahí y se acomoda a
    lo que queda de tramo)."""
    from .video import TRANSICION

    def dibujar(capa, pr, dt):
        s = min(1.0, (dt - t_cambio) / fundido) if b and dt > t_cambio else 0.0
        if a and (s < 1 or not sustituye):
            if s <= 0 or not sustituye:
                a(capa, pr, dt)
            else:   # «a» se va mientras entra «b»: no quedan sus rótulos debajo
                tmp = Image.new("RGBA", capa.size, (0, 0, 0, 0))
                a(tmp, pr, dt)
                tmp.putalpha(tmp.getchannel("A").point(lambda v: int(v * (1 - s))))
                capa.alpha_composite(tmp)
        if s > 0:
            dtb = dt - t_cambio + TRANSICION if sustituye else dt
            if s >= 1:
                b(capa, pr, dtb)
                return
            tmp = Image.new("RGBA", capa.size, (0, 0, 0, 0))
            b(tmp, pr, dtb)
            tmp.putalpha(tmp.getchannel("A").point(lambda v: int(v * s)))
            capa.alpha_composite(tmp)
    if sustituye and hasattr(b, "ajustar"):
        dibujar.ajustar = lambda dur: b.ajustar(max(3.0, dur - t_cambio + TRANSICION))
    return dibujar


def _juntar_capas(*fs):
    def dibujar(capa, pr, dt):
        for f_ in fs:
            f_(capa, pr, dt)
    con_ritmo = [f_ for f_ in fs if hasattr(f_, "ajustar")]
    if con_ritmo:   # animaciones que se acomodan a lo que dura el tramo
        dibujar.ajustar = lambda dur: [f_.ajustar(dur) for f_ in con_ritmo]
    return dibujar


def _capa_poligonos(grupos, con_lista=False, consejos=None):
    cache = {}

    def dibujar(capa, pr, dt):
        from .mapa import es_canaria, lonlat_mapa
        d = ImageDraw.Draw(capa)
        pulso = 0.75 + 0.25 * math.sin(dt * 4)
        clave = (tuple(pr.vista), pr.ancho, pr.alto)
        if clave not in cache:   # provincias pintadas enteras y costa subrayada (se calcula una vez)
            cache[clave] = pintar_avisos(grupos, pr, alfa=170)[0]
        lay = cache[clave].copy()
        lay.putalpha(lay.getchannel("A").point(lambda a: int(a * pulso)))
        capa.alpha_composite(lay, (0, MAPA_Y0))
        if con_lista:  # etiquetas con el nivel y el fenómeno
            y = MAPA_Y0 + 30
            for gr in grupos[:3]:
                txt = f"AVISO {gr['nivel'].upper()} · {gr['fenomeno'].upper()}"
                f = fuente("Black", 40)
                w = f.getlength(txt) + 50
                d.rounded_rectangle([40, y, 40 + w, y + 64], radius=32, fill=COLOR_NIVEL[gr["nivel"]] + (240,))
                d.text((40 + w / 2, y + 32), txt, font=f, fill=(255, 255, 255), anchor="mm")
                y += 78
        if consejos:
            capa_osc = (5, 12, 30, 200)
            d.rounded_rectangle([40, MAPA_Y0 + 120, ANCHO - 150, MAPA_Y0 + 140 + 150 * len(consejos)], radius=30,
                                fill=capa_osc)
            for k, txt in enumerate(consejos):
                s = min(1, max(0, (dt - 0.3 - k * 0.5) / 0.3))
                if s <= 0:
                    continue
                y = MAPA_Y0 + 160 + k * 150
                d.ellipse([70, y + 10, 130, y + 70], fill=ACENTO + (int(255 * s),))
                d.text((100, y + 40), str(k + 1), font=fuente("Black", 40), fill=(15, 25, 50), anchor="mm")
                f = fuente("ExtraBold", 44)
                d.text((160, y + 40), txt, font=f, fill=(255, 255, 255, int(255 * s)), anchor="lm")
    return dibujar


def pintar_avisos(grupos, pr, alfa=120):
    """Capa (ANCHO × MAPA_H) con los avisos pintados como se ven en la tele:
    - oleaje / fenómenos costeros: se subraya la LÍNEA DE COSTA de la zona afectada con el color del nivel;
    - el resto: se pinta la ZONA del aviso (su polígono oficial de AEMET, dentro de tierra) con el color del nivel."""
    import numpy as np
    from .mapa import es_canaria, etiquetas_provincias, lonlat_mapa
    lab, nombres, costa = etiquetas_provincias(pr)
    h, w = lab.shape
    out = np.zeros((h, w, 4), np.uint8)
    vistos = []
    for gr in sorted(grupos, key=lambda x: NIVELES[x["nivel"]]):          # el nivel más alto queda encima
        col = COLOR_NIVEL[gr["nivel"]]
        poli = Image.new("L", (w, h), 0)
        dp = ImageDraw.Draw(poli)
        for pol in gr["poligonos"]:
            pts = []
            for lo, la in pol:
                if es_canaria(la):
                    if not pr.muestra_canarias:
                        continue
                    lo, la = lonlat_mapa(lo, la, True)
                pts.append(pr(lo, la))
            if len(pts) >= 3:
                dp.polygon(pts, fill=255)
        pm = np.array(poli) > 0
        if not pm.any():
            continue
        if "coster" in gr["fenomeno"].lower():
            cerca = np.array(poli.filter(ImageFilter.MaxFilter(31))) > 0
            linea = Image.fromarray(((costa & cerca) * 255).astype(np.uint8)).filter(ImageFilter.MaxFilter(9))
            m = np.array(linea) > 0
            if m.any():
                out[m] = col + (235,)
                vistos.append(gr)
                provs = {}
                cerca2 = np.array(poli.filter(ImageFilter.MaxFilter(41))) > 0
                for i in np.unique(lab[cerca2]):
                    if i <= 0:
                        continue
                    sel = m & (np.array(Image.fromarray(((lab == i) * 255).astype(np.uint8)).filter(
                        ImageFilter.MaxFilter(15))) > 0)
                    if sel.any():
                        ys, xs = np.nonzero(sel)
                        provs[nombres[i - 1]] = (float(xs.mean()), float(ys.mean()), int(xs.size))
                gr.setdefault("_provs", {})[tuple(pr.vista)] = provs
        else:
            dentro = lab[pm]
            dentro = dentro[dentro > 0]
            if dentro.size == 0:
                continue
            idx, cuenta = np.unique(dentro, return_counts=True)
            pintadas = []
            for i, c in zip(idx, cuenta):
                total = (lab == i).sum()
                nombre_p = nombres[i - 1].lower()
                if "palmas" in nombre_p or "tenerife" in nombre_p:
                    # Canarias: se pinta cada ISLA con aviso, no la provincia entera (con Gran Canaria en naranja,
                    # Lanzarote y Fuerteventura salían en naranja aunque su aviso era amarillo)
                    from scipy.ndimage import label as _componentes
                    comp, n = _componentes(lab == i)
                    algo = False
                    for k in range(1, n + 1):
                        isla = comp == k
                        if (isla & pm).any():
                            out[isla] = col + (alfa,)
                            algo = True
                    if algo:
                        pintadas.append(i)
                    continue
                if c > 0:
                    # se pinta SOLO la zona del aviso (como en el mapa de AEMET), no la provincia entera: con el rojo
                    # del norte de Cáceres salía toda Extremadura en rojo (9/11/2026)
                    zona_p = pm & (lab == i)
                    out[zona_p] = col + (alfa,)
                    pintadas.append(i)
            if pintadas:
                vistos.append(gr)
                provs = {}
                for i in pintadas:
                    ys, xs = np.nonzero(lab == i)
                    provs[nombres[i - 1]] = (float(xs.mean()), float(ys.mean()), int(xs.size))
                gr.setdefault("_provs", {})[tuple(pr.vista)] = provs
    return Image.fromarray(out, "RGBA"), vistos


def capa_avisos_suave(grupos, alfa=120, leyenda=True):
    """Zonas con aviso (amarillo, naranja o rojo) coloreadas suavemente bajo las tarjetas del parte, con leyenda."""
    cache = {}

    def dibujar(capa, pr, dt):
        aparece = min(1.0, max(0.0, dt / 0.6))
        clave = (tuple(pr.vista), pr.ancho, pr.alto)
        if clave not in cache:
            img, vis = pintar_avisos(grupos, pr, alfa=alfa)
            full = Image.new("RGBA", capa.size, (0, 0, 0, 0)); full.alpha_composite(img, (0, MAPA_Y0))
            cache[clave] = (full, vis)
        lay, vistos = cache[clave]
        if aparece < 1:
            lay = lay.copy(); lay.putalpha(lay.getchannel("A").point(lambda a: int(a * aparece)))
        capa.alpha_composite(lay)
        d = ImageDraw.Draw(capa)
        y = MAPA_Y0 + MAPA_H - 80            # leyenda abajo a la derecha
        for gr in ([] if not leyenda else list(dict.fromkeys((x["nivel"], nombre_fen(x["fenomeno"])) for x in reversed(vistos)))[:3]):
            nivel, fen = gr
            txt = f"AVISO {nivel.upper()} · {fen.upper()}"
            f = fuente("Black", 30)
            w = f.getlength(txt) + 44
            col = COLOR_NIVEL[nivel]
            x0 = ANCHO - 30 - w   # abajo a la derecha: abajo a la izquierda está el recuadro de Canarias
            d.rounded_rectangle([x0, y, x0 + w, y + 50], radius=25, fill=col + (int(235 * aparece),))
            d.text((x0 + w / 2, y + 25), txt, font=f, fill=(15, 25, 50) if nivel == "amarillo" else (255, 255, 255),
                   anchor="mm")
            y -= 60
    return dibujar


def nieblas_de(grupos) -> list[dict]:
    """Puntos (centro de cada zona) de los avisos por niebla, con la visibilidad si AEMET la da."""
    out = []
    for gr in grupos or []:
        if "niebla" not in gr["fenomeno"].lower():
            continue
        m = re.search(r"visibilidad[^0-9]{0,30}(\d+)\s*m", " ".join(gr.get("descripciones") or [gr.get("descripcion") or ""]).lower())
        for pol in gr.get("poligonos") or []:
            if len(pol) >= 3:
                out.append({"lon": sum(p[0] for p in pol) / len(pol), "lat": sum(p[1] for p in pol) / len(pol),
                            "vis": int(m.group(1)) if m else None, "nivel": gr["nivel"]})
    return out[:4]


ICONO_AVISO = {"lluvias": "lluvia", "tormentas": "tormenta", "nevadas": "nieve", "vientos": "viento",
               "nieblas": "niebla", "costeros": "viento", "temperaturas máximas": "calor", "temperaturas mínimas": "helada"}


def _nombre_prov(n: str) -> str:
    return n.split("/")[-1].replace("Santa Cruz De Tenerife", "Tenerife").replace("Illes Balears", "Baleares")


def capa_fichas(grupos, prev_dia=None):
    """Para el bloque de avisos: una ficha por aviso junto a su zona (icono animado, nivel, sitio y dato) y, para que
    el mapa no quede vacío, heladas y rachas fuertes de ese día aunque no tengan aviso."""
    from .mapa import icono, fase_de

    def dibujar(capa, pr, dt, cajas=()):
        from .mapa import etiquetas_provincias
        s_ = min(1.0, max(0.0, (dt - 0.3) / 0.4))
        if s_ <= 0:
            return
        d = ImageDraw.Draw(capa)
        puestas = cajas if isinstance(cajas, list) else list(cajas)
        visibles = [x for x in grupos or [] if (x.get("_provs") or {}).get(tuple(pr.vista))]
        n_ley = min(3, len({(x["nivel"], nombre_fen(x["fenomeno"])) for x in visibles}))
        from .config import RECUADRO_CANARIAS
        x0_, y1_ = pr(RECUADRO_CANARIAS[0], RECUADRO_CANARIAS[2])
        x1_, y0_ = pr(RECUADRO_CANARIAS[1], RECUADRO_CANARIAS[3])
        if 0 <= x0_ < ANCHO and 0 <= y0_ < MAPA_H:   # el recuadro de Canarias tampoco se tapa
            puestas.append((x0_, MAPA_Y0 + y0_, x1_, MAPA_Y0 + y1_))
        if n_ley:   # la leyenda de avisos (abajo a la derecha) no se pisa
            puestas.append((ANCHO - 560, MAPA_Y0 + MAPA_H - 80 - 60 * (n_ley - 1) - 14, ANCHO, MAPA_Y0 + MAPA_H - 16))
        fichas = []
        for gr in sorted(grupos or [], key=lambda x: -NIVELES[x["nivel"]]):
            provs = (gr.get("_provs") or {}).get(tuple(pr.vista)) or {}
            if not provs or "niebla" in gr["fenomeno"]:
                continue   # la niebla ya lleva su insignia animada
            por_com = {}
            for p_, (x, y, n) in provs.items():
                por_com.setdefault(COMUNIDAD_PROV.get(p_, p_), []).append((p_, x, y, n))
            dato = dato_aviso(gr) if len(por_com) == 1 else ""
            dato = dato.replace(" EN 1 HORA", "/H") if dato else ""
            for com, lista in sorted(por_com.items(), key=lambda kv: -sum(t[3] for t in kv[1])):
                tot = sum(t[3] for t in lista)
                x = sum(t[1] * t[3] for t in lista) / tot
                y = sum(t[2] * t[3] for t in lista) / tot
                sitio = _nombre_prov(lista[0][0]) if len(lista) == 1 else com
                fichas.append((x, MAPA_Y0 + y, COLOR_NIVEL[gr["nivel"]], ICONO_AVISO.get(gr["fenomeno"].lower(), "lluvia"),
                               sitio.upper(), (nombre_fen(gr["fenomeno"]) + (f" · {dato}" if dato else "")).upper(),
                               gr["nivel"], com.upper()))
        extra = []
        pd = prev_dia or []
        for c in sorted(pd, key=lambda c: -c["tmax"])[:2]:          # ola de calor / calor extremo
            if c["tmax"] >= 38:
                extra.append((c, "calor", (255, 120, 60), c["nombre"].upper(), f"CALOR EXTREMO · {c['tmax']}°"))
        for c in sorted(pd, key=lambda c: c["tmin"])[:3]:            # frío extremo y heladas
            if c["tmin"] <= -5:
                extra.append((c, "helada", (120, 170, 255), c["nombre"].upper(), f"FRÍO EXTREMO · {c['tmin']}°"))
            elif c["tmin"] <= 0:
                extra.append((c, "helada", (140, 200, 255), c["nombre"].upper(), f"HELADA · {c['tmin']}°"))
        for c in [c for c in pd if c.get("granizo")][:2]:              # granizo
            extra.append((c, "granizo", (200, 220, 255), c["nombre"].upper(), "POSIBLE GRANIZO"))
        for c in [c for c in pd if c.get("icono") == "tormenta" and not c.get("granizo")][:2]:
            extra.append((c, "tormenta", (255, 214, 90), c["nombre"].upper(), "TORMENTAS"))
        if pd:   # para que el mapa nunca quede vacío: lo más caluroso y lo más frío del día
            if not any(e_[4].startswith("CALOR") for e_ in extra):
                c = max(pd, key=lambda c: c["tmax"])
                extra.append((c, "sol", (255, 170, 60), c["nombre"].upper(), f"MÁXIMA · {c['tmax']}°"))
            if not any(e_[4].startswith(("HELADA", "FRÍO")) for e_ in extra):
                c = min(pd, key=lambda c: c["tmin"])
                extra.append((c, "nubes", (140, 200, 255), c["nombre"].upper(), f"MÍNIMA · {c['tmin']}°"))
        for c in sorted(prev_dia or [], key=lambda c: -(c.get("racha") or 0))[:2]:
            if (c.get("racha") or 0) >= 60:
                extra.append((c, "viento", (200, 220, 255), c["nombre"].upper(), f"RACHAS · {round(c['racha'])} KM/H"))
        # Una sola ficha por sitio: si en Tenerife hay lluvia, viento, oleaje y tormentas, van juntas (antes salían
        # cuatro fichas apiladas y se solapaban)
        juntas = {}
        for x, y, col, ic, l1, l2, nivel, com in fichas:   # por comunidad: «Tenerife» y «Canarias» van juntas
            if com in juntas:
                j_ = juntas[com]
                if l1 != j_[4]:
                    j_[4] = com
                if l2.split(" · ")[0] not in [t.split(" · ")[0] for t in j_[5]]:
                    j_[5].append(l2)
            else:
                juntas[com] = [x, y, col, ic, l1, [l2], nivel]
        fichas = []
        f2 = fuente("ExtraBold", 24)
        for x, y, col, ic, l1, ls, nivel in juntas.values():
            lineas = [ls[0]]
            if len(ls) > 1:
                resto = " · ".join(t.split(" · ")[0] if len(ls) > 2 else t for t in ls[1:])
                while f2.getlength(resto) > 430 and " · " in resto:
                    resto = resto.rsplit(" · ", 1)[0] + " Y MÁS"
                lineas.append(resto)
            fichas.append((x, y, col, ic, l1, lineas, nivel))
        for c, ic, col, l1, l2 in extra:
            x, y = pr.ciudad(c)
            fichas.append((x, MAPA_Y0 + y, col, ic, l1, [l2], "info"))
        f1 = fuente("Black", 30)
        f1c = fuente("Black", 25)
        n_av = sum(1 for f_ in fichas if f_[6] != "info")
        # Con muchos avisos, los extras (máxima, mínima, rachas) sobran: solo estorban y empujan las fichas lejos
        fichas = [f_ for f_ in fichas if f_[6] != "info"] + \
                 [f_ for f_ in fichas if f_[6] == "info"][:(0 if n_av >= 5 else 2 if n_av >= 3 else 9)]

        def _corta(p, q, r, m=4):
            """¿El segmento p-q pasa por dentro del rectángulo r (con margen m)?"""
            x0, y0, x1, y1 = r[0] - m, r[1] - m, r[2] + m, r[3] + m
            (ax, ay), (bx, by) = p, q
            t0, t1 = 0.0, 1.0
            for d_, lo, hi, o in ((bx - ax, x0, x1, ax), (by - ay, y0, y1, ay)):   # recorte de Liang-Barsky
                if abs(d_) < 1e-9:
                    if not lo <= o <= hi:
                        return False
                    continue
                ta, tb = (lo - o) / d_, (hi - o) / d_
                if ta > tb:
                    ta, tb = tb, ta
                t0, t1 = max(t0, ta), min(t1, tb)
                if t0 > t1:
                    return False
            return True

        anclas = [(f_[0], f_[1]) for f_ in fichas[:9]]   # el punto que señala cada ficha: nadie lo tapa
        lineas_puestas = []                              # líneas ya trazadas: ninguna ficha se les pone encima
        fichas_puestas = []                              # fichas ya colocadas: ninguna línea las cruza

        def _hueco(x, y, w, h, pasos):
            """Sitio libre para una ficha de w×h PEGADA a su zona (como mucho `pasos`·22 px): una ficha lejos de su
            sitio confunde más que ayuda (Murcia acabó encima de Ourense el 11-nov). Ni pisa otra ficha, ni tapa el
            punto que señala otra, ni su línea cruza otra ficha, ni se pone encima de la línea de otra."""
            for paso in range(0, pasos + 1):
                for dx, dy in ((0, -1), (0, 1), (1, 0), (-1, 0), (1, -1), (-1, -1), (1, 1), (-1, 1)):
                    cx, cy = x + dx * paso * 22, y - 70 + dy * paso * 22
                    r = (cx - w / 2 - 6, cy - h / 2 - 6, cx + w / 2 + 6, cy + h / 2 + 6)
                    borde = (cx, cy + h / 2 if cy < y else cy - h / 2)
                    if 10 + w / 2 < cx < ANCHO - 140 - w / 2 and MAPA_Y0 + h / 2 < cy < MAPA_Y0 + MAPA_H - h / 2 - 20 \
                            and not any(r[0] < b[2] and r[2] > b[0] and r[1] < b[3] and r[3] > b[1] for b in puestas) \
                            and not any((ax, ay) != (x, y) and r[0] - 8 < ax < r[2] + 8 and r[1] - 8 < ay < r[3] + 8
                                        for ax, ay in anclas) \
                            and not any(_corta(borde, (x, y), b) for b in fichas_puestas) \
                            and not any(_corta(p_, q_, r, 0) for p_, q_ in lineas_puestas):
                        return cx, cy
                    if paso == 0:
                        break
            return None

        colocadas = []
        for k, (x, y, col, ic, l1, lineas, nivel) in enumerate(fichas[:9]):
            w = max([f1.getlength(l1)] + [f2.getlength(t) for t in lineas]) + 112
            h = 76 + 30 * (len(lineas) - 1)
            pos = _hueco(x, y, w, h, 7)
            compacta = False
            if not pos:   # no cabe entera cerca: solo el nombre, pequeño, junto a su zona; y si tampoco, no se pone
                compacta = True
                w, h = f1c.getlength(l1) + 74, 50
                pos = _hueco(x, y, w, h, 6)
            if not pos:
                try:
                    from . import control
                    control.anotar("aviso", f"la ficha de {l1} no cabe junto a su zona y no se pone")
                except Exception:  # noqa: BLE001
                    pass
                continue
            cx, cy = pos
            caja = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
            puestas.append(caja)
            fichas_puestas.append(caja)
            borde = (cx, cy + h / 2 if cy < y else cy - h / 2)
            dentro = caja[0] <= x <= caja[2] and caja[1] <= y <= caja[3]   # la ficha está encima de su punto: sin línea
            if not dentro:
                lineas_puestas.append((borde, (x, y)))
            colocadas.append((k, x, y, col, ic, l1, lineas, cx, cy, w, h, compacta, borde, dentro))
        a = int(240 * s_)
        for k, x, y, col, ic, l1, lineas, cx, cy, w, h, compacta, borde, dentro in colocadas:   # primero las líneas
            if not dentro:
                d.line([borde, (x, y)], fill=(255, 255, 255, int(170 * s_)), width=3)
                d.ellipse([x - 7, y - 7, x + 7, y + 7], fill=(255, 255, 255, a), outline=(8, 20, 45, a), width=3)
        for k, x, y, col, ic, l1, lineas, cx, cy, w, h, compacta, borde, dentro in colocadas:   # y encima, las fichas
            d.rounded_rectangle([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2], radius=22, fill=(10, 22, 48, a),
                                outline=col + (a,), width=5 if not compacta else 4)
            im = icono(ic, 40 if compacta else 64, fase_de(dt, k * 0.4))
            if s_ < 1:
                im = im.copy(); im.putalpha(im.getchannel("A").point(lambda v: int(v * s_)))
            if compacta:
                capa.alpha_composite(im, (int(cx - w / 2 + 12), int(cy - 20)))
                d.text((cx - w / 2 + 60, cy), l1, font=f1c, fill=(255, 255, 255, int(255 * s_)), anchor="lm")
                continue
            capa.alpha_composite(im, (int(cx - w / 2 + 14), int(cy - 32)))
            y0 = cy - h / 2 + 24
            d.text((cx - w / 2 + 90, y0), l1, font=f1, fill=(255, 255, 255, int(255 * s_)), anchor="lm")
            for j, t in enumerate(lineas):
                d.text((cx - w / 2 + 90, y0 + 32 + 30 * j), t, font=f2,
                       fill=(col if j == 0 else (225, 232, 245)) + (int(255 * s_),), anchor="lm")
    return dibujar


def capa_tormentas(prev):
    """Insignia con rayo que parpadea donde hay tormentas (y 'GRANIZO' si es posible), esquivando las tarjetas."""
    sitios = [c for c in prev or [] if c.get("icono") == "tormenta" or c.get("granizo")]
    sitios = sorted(sitios, key=lambda c: (not c.get("granizo"), -(c.get("lluvia") or 0)))[:3]

    def rayo(d, x, y, brillo):
        pts = [(x + 6, y - 14), (x - 4, y + 2), (x + 2, y + 2), (x - 3, y + 15), (x + 9, y - 3), (x + 3, y - 3), (x + 8, y - 14)]
        d.polygon(pts, fill=(255, 214, 40, int(255 * brillo)))

    def dibujar(capa, pr, dt, cajas=()):
        if not sitios:
            return
        s_ = min(1.0, max(0.0, (dt - 0.3) / 0.4))
        if s_ <= 0:
            return
        d = ImageDraw.Draw(capa)
        puestas = cajas if isinstance(cajas, list) else list(cajas)
        f = fuente("Black", 28)
        from .video import CAJAS_CIUDAD
        for k, c in enumerate(sitios):
            x, y = pr.ciudad(c); y += MAPA_Y0
            txt = "GRANIZO" if c.get("granizo") else "TORMENTA"
            w, h = f.getlength(txt) + 70, 50
            pos = None
            cj = CAJAS_CIUDAD.get(c["nombre"])
            if cj:   # pegada a su tarjeta: justo debajo (o encima si no cabe)
                for cy in (cj[3] + h / 2 - 6, cj[1] - h / 2 + 6):
                    cx = (cj[0] + cj[2]) / 2
                    r = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
                    if MAPA_Y0 + h / 2 < cy < MAPA_Y0 + MAPA_H - h / 2 and not any(
                            r[0] < b[2] and r[2] > b[0] and r[1] < b[3] and r[3] > b[1] for b in puestas if b != cj):
                        pos = (cx, cy)
                        break
            for paso in range(0 if not pos else 99, 8):   # cerca de su ciudad o nada (la tarjeta ya lleva la tormenta)
                for dx, dy in ((0, 1), (1, 0), (-1, 0), (0, -1), (1, 1), (-1, 1)):
                    cx, cy = x + dx * paso * 22, y + 38 + dy * paso * 22
                    r = (cx - w / 2 - 6, cy - h / 2 - 6, cx + w / 2 + 6, cy + h / 2 + 6)
                    if 10 + w / 2 < cx < ANCHO - 20 - w / 2 and MAPA_Y0 + h < cy < MAPA_Y0 + MAPA_H - h \
                            and not any(r[0] < b[2] and r[2] > b[0] and r[1] < b[3] and r[3] > b[1] for b in puestas):
                        pos = (cx, cy); break
                    if paso == 0:
                        break
                if pos:
                    break
            if not pos:
                continue
            cx, cy = pos
            puestas.append((cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2))
            fl = (math.sin(dt * 9 + k * 2) > 0.55)           # destello del rayo
            fondo = (70, 60, 110) if not fl else (110, 95, 170)
            d.rounded_rectangle([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2], radius=25,
                                fill=fondo + (int(240 * s_),), outline=(255, 214, 40, int(230 * s_)), width=3)
            rayo(d, cx - w / 2 + 22, cy, s_ * (1.0 if fl else 0.75))
            if c.get("granizo"):
                for j in range(3):
                    u = (dt * 1.2 + j / 3) % 1
                    gx, gy = cx - w / 2 + 34 + j * 6, cy - 6 + u * 16
                    d.ellipse([gx - 3, gy - 3, gx + 3, gy + 3], fill=(230, 240, 255, int(230 * (1 - u) * s_)))
            d.text((cx - w / 2 + 48, cy), txt, font=f, fill=(255, 255, 255, int(255 * s_)), anchor="lm")
    return dibujar


def combinar_encima(*funcs):
    funcs = [f for f in funcs if f]
    if not funcs:
        return None
    def dibujar(capa, pr, dt, cajas=()):
        acc = list(cajas)   # cada capa añade lo que pone, para que la siguiente no lo pise
        for f in funcs:
            f(capa, pr, dt, acc)
    return dibujar


_OLAS = {}


def _ola_sprite(fase: float) -> Image.Image:
    """Icono de ola rompiendo (48×44), dibujado con supermuestreo; 24 fotogramas en bucle."""
    k = int((fase * 12) % 24)
    if k in _OLAS:
        return _OLAS[k]
    S, W, H = 4, 48, 44
    im = Image.new("RGBA", (W * S, H * S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    t = k / 24 * 2 * math.pi
    sx, sy = math.sin(t) * 2.5, math.cos(t) * 1.8          # balanceo de la cresta
    P = lambda px, py: ((px + sx) * S, (py + sy) * S)
    # cuerpo de la ola: sube desde la izquierda, cresta arriba a la derecha y cae con un rizo
    cuerpo = [P(2, 40), P(4, 34), P(9, 27), P(15, 19), P(22, 12), P(30, 8), P(37, 8), P(42, 11), P(44, 16),
              P(42, 21), P(38, 22), P(35, 19), P(36, 15), P(33, 15), P(29, 19), P(28, 26), P(31, 33), P(36, 38),
              P(40, 40)]
    d.polygon(cuerpo, fill=(255, 255, 255, 255))
    # hueco del rizo (azul) y espuma
    d.ellipse([*P(29, 15), *P(37, 22)], fill=(40, 120, 220, 255))
    for fx, fy, r in ((40, 10, 2.2), (44, 13, 1.8), (35, 7, 1.6)):
        cx, cy = P(fx, fy)
        d.ellipse([cx - r * S, cy - r * S, cx + r * S, cy + r * S], fill=(255, 255, 255, 255))
    # línea de agua que avanza por debajo
    pts = [((i) * S, (42 + 1.6 * math.sin(i / 6 - t * 2)) * S) for i in range(0, W + 1)]
    d.line(pts, fill=(200, 230, 255, 255), width=3 * S)
    im = im.resize((W, H), Image.LANCZOS)
    _OLAS[k] = im
    return im


def capa_mar_nieve(olas: list[dict], nieves: list[dict], nieblas: list[dict] | None = None):
    """Altura de las olas en el mar (insignia azul con ola) y cota de nieve en la montaña (copo con la cota)."""
    nieves = sorted(nieves, key=lambda e: (-e["cm"], e["cota"]))[:5]   # solo las principales
    olas = sorted(olas, key=lambda o: -o["olas"])[:5]
    def copo(d, x, y, r=17, col=(70, 140, 230), giro=0.0):
        """Copo que gira despacio."""
        for k in range(6):
            a = k * math.pi / 3 + giro
            x1, y1 = x + math.cos(a) * r, y + math.sin(a) * r
            d.line([(x, y), (x1, y1)], fill=col, width=4)
            bx, by = x + math.cos(a) * r * .55, y + math.sin(a) * r * .55
            for da in (.7, -.7):
                d.line([(bx, by), (bx + math.cos(a + da) * r * .35, by + math.sin(a + da) * r * .35)], fill=col, width=3)

    def bruma(d, x, y, w=40, fase=0.0, col=(255, 255, 255)):
        """Tres franjas de niebla que se deslizan a un lado y a otro."""
        for k in range(3):
            desp = math.sin(fase * 1.6 + k * 2.1) * 6
            y0 = y - 12 + k * 12
            x0, x1 = x + desp + (k % 2) * 5, x + w + desp - ((k + 1) % 2) * 6
            d.line([(x0, y0), (x1, y0)], fill=col + (int(255 - k * 40),), width=6)
            d.ellipse([x0 - 3, y0 - 3, x0 + 3, y0 + 3], fill=col + (int(255 - k * 40),))
            d.ellipse([x1 - 3, y0 - 3, x1 + 3, y0 + 3], fill=col + (int(255 - k * 40),))

    def libre(x, y, w, h, cajas, puestas, mar=None):
        """Mueve la insignia lo justo para no tapar tarjetas ni otras insignias (y que no se salga del mapa).
        Con `mar` (máscara de tierra): primero se busca un hueco cerca y entero sobre el mar; si no lo hay (costa
        pegada al borde del mapa), se admite que roce un poco la costa antes que llevársela lejos de su zona."""
        def tierra(cx, cy):
            if mar is None:
                return 0.0
            caja = mar.crop((int(cx - w / 2), int(cy - MAPA_Y0 - h / 2), int(cx + w / 2), int(cy - MAPA_Y0 + h / 2)))
            hist = caja.histogram()
            return 1 - hist[0] / max(1, sum(hist))

        def tapa(cx, cy):
            r = (cx - w / 2 - 6, cy - h / 2 - 6, cx + w / 2 + 6, cy + h / 2 + 6)
            return any(r[0] < b[2] and r[2] > b[0] and r[1] < b[3] and r[3] > b[1] for b in list(cajas) + puestas)

        for tolerancia, pasos in ((0.0, 8), (0.45, 8), (0.0, 11)):   # si no cabe en el mar cerca, no se pone
            for paso in range(0, pasos):
                for dx, dy in ((0, 1), (0, -1), (1, 0), (-1, 0), (1, 1), (-1, 1), (1, -1), (-1, -1)):
                    cx, cy = x + dx * paso * 22, y + dy * paso * 22
                    if 4 + w / 2 < cx < ANCHO - 140 - w / 2 and MAPA_Y0 + h < cy < MAPA_Y0 + MAPA_H - h \
                            and not tapa(cx, cy) and tierra(cx, cy) <= tolerancia:
                        return cx, cy
                    if paso == 0:
                        break
        return None

    def dibujar(capa, pr, dt, cajas=()):
        from .mapa import es_canaria, lonlat_mapa, mascara_tierra
        d = ImageDraw.Draw(capa)
        s_ = min(1.0, max(0.0, (dt - 0.2) / 0.4))
        if s_ <= 0:
            return
        puestas = []
        for o in olas:
            lo, la = o["lon"], o["lat"]
            if es_canaria(la):
                if not pr.muestra_canarias:
                    continue
                lo, la = lonlat_mapa(lo, la, True)
            x, y = pr(lo, la); y += MAPA_Y0
            if not (60 < x < ANCHO - 60 and MAPA_Y0 + 30 < y < MAPA_Y0 + MAPA_H - 30):
                continue
            txt = f"{str(o['olas']).replace('.', ',')} m"
            f = fuente("Black", 34)
            w = f.getlength(txt) + 86
            pos = libre(x, y, w, 56, cajas, puestas, mar=mascara_tierra(pr))
            if not pos:
                continue
            x, y = pos
            puestas.append((x - w / 2, y - 28, x + w / 2, y + 28))
            col = (20, 90, 200) if o["olas"] < 5 else (200, 40, 60)
            d.rounded_rectangle([x - w / 2, y - 28, x + w / 2, y + 28], radius=28, fill=col + (int(240 * s_),),
                                outline=(255, 255, 255, int(230 * s_)), width=3)
            capa.alpha_composite(_ola_sprite(dt), (int(x - w / 2 + 10), int(y - 22)))
            d.text((x - w / 2 + 64, y), txt, font=f, fill=(255, 255, 255, int(255 * s_)), anchor="lm")
        for nb in (nieblas or []):
            lo, la = nb["lon"], nb["lat"]
            if es_canaria(la):
                if not pr.muestra_canarias:
                    continue
                lo, la = lonlat_mapa(lo, la, True)
            x, y = pr(lo, la); y += MAPA_Y0
            if not (40 < x < ANCHO - 40 and MAPA_Y0 + 20 < y < MAPA_Y0 + MAPA_H - 20):
                continue
            l1 = "NIEBLA"
            l2 = f"visib. {nb['vis']} m" if nb.get("vis") else ""
            f1, f2 = fuente("Black", 30), fuente("ExtraBold", 22)
            w = max(f1.getlength(l1), f2.getlength(l2) if l2 else 0) + 84
            hh = 64 if l2 else 52
            pos = libre(x, y, w, hh, cajas, puestas)
            if not pos:
                continue
            x, y = pos
            puestas.append((x - w / 2, y - hh / 2, x + w / 2, y + hh / 2))
            d.rounded_rectangle([x - w / 2, y - hh / 2, x + w / 2, y + hh / 2], radius=hh / 2,
                                fill=(120, 132, 150, int(240 * s_)), outline=(255, 255, 255, int(220 * s_)), width=3)
            from .mapa import icono as _icono, fase_de as _fase
            capa.alpha_composite(_icono("niebla", 56, _fase(dt)), (int(x - w / 2 + 6), int(y - 28)))
            d.text((x - w / 2 + 66, y - (8 if l2 else 0)), l1, font=f1, fill=(255, 255, 255, int(255 * s_)), anchor="lm")
            if l2:
                d.text((x - w / 2 + 66, y + 17), l2, font=f2, fill=(225, 232, 245, int(255 * s_)), anchor="lm")
        for n in nieves:
            x, y = pr(n["lon"], n["lat"]); y += MAPA_Y0
            if not (60 < x < ANCHO - 60 and MAPA_Y0 + 30 < y < MAPA_Y0 + MAPA_H - 30):
                continue
            l1, l2 = f"{n['cota']:,} m".replace(",", "."), f"{n['cm']} cm"
            f1, f2 = fuente("Black", 32), fuente("ExtraBold", 24)
            w = max(f1.getlength(l1), f2.getlength(l2)) + 74
            pos = libre(x, y, w, 68, cajas, puestas)
            if not pos:
                continue
            x, y = pos
            puestas.append((x - w / 2, y - 34, x + w / 2, y + 34))
            d.rounded_rectangle([x - w / 2, y - 34, x + w / 2, y + 34], radius=18, fill=(255, 255, 255, int(245 * s_)),
                                outline=(70, 140, 230, int(255 * s_)), width=4)
            copo(d, x - w / 2 + 30, y, giro=dt * 0.9)
            for k in range(3):   # copitos que caen junto a la insignia
                u = (dt * 0.6 + k / 3) % 1
                fx, fy = x - w / 2 + 12 + k * 14, y + 36 + u * 28
                d.ellipse([fx - 3, fy - 3, fx + 3, fy + 3], fill=(255, 255, 255, int(220 * (1 - u) * s_)))
            d.text((x - w / 2 + 56, y - 9), l1, font=f1, fill=(20, 40, 90, int(255 * s_)), anchor="lm")
            d.text((x - w / 2 + 56, y + 18), l2, font=f2, fill=(70, 120, 200, int(255 * s_)), anchor="lm")
        if isinstance(cajas, list):
            cajas.extend(puestas)
    return dibujar


def combinar(*funcs):
    funcs = [f for f in funcs if f]
    if not funcs:
        return None
    def dibujar(capa, pr, dt):
        for f in funcs:
            f(capa, pr, dt)
    return dibujar


def nombre_fen(f: str) -> str:
    from .gancho import nombre_fenomeno
    return nombre_fenomeno(f)


def avisos_por_dia(dias: dict) -> dict:
    """{clave_día: grupos de avisos de AEMET (todos los niveles) que afectan a ese día} para semanales y finde."""
    clave = os.environ.get("AEMET_API_KEY", "").strip()
    if not clave:
        return {}
    try:
        avisos = descargar_avisos(clave)
    except Exception as e:  # noqa: BLE001
        log.warning("Avisos para el vídeo semanal: %s", e)
        return {}
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Madrid")
    out = {}
    for k, d in dias.items():
        ini_d = datetime(d.year, d.month, d.day, tzinfo=tz); fin_d = ini_d + timedelta(days=1)
        vig = []
        for a in avisos:
            try:
                ini, fin = datetime.fromisoformat(a["inicio"]), datetime.fromisoformat(a["fin"])
            except (TypeError, ValueError):
                continue
            if fin > ini_d and ini < fin_d:
                vig.append(a)
        if vig:
            out[k] = agrupar(vig)
    return out


def texto_avisos(por_dia: dict) -> str:
    """Resumen de los avisos previstos para el prompt (con el dato: litros, km/h, altura de las olas…)."""
    partes = []
    for k, grupos in por_dia.items():
        for gr in sorted(grupos, key=lambda x: -NIVELES[x["nivel"]])[:4]:
            sit = sitios_aviso(gr)
            zonas = ", ".join(sit if gr["nivel"] in ("rojo", "naranja") else sit[:3])
            dato = dato_aviso(gr)
            partes.append(f"{k}: aviso {gr['nivel']} por {nombre_fen(gr['fenomeno'])} en {zonas}"
                          + (f" ({dato.lower()})" if dato else ""))
    if not partes:
        return ""
    return ("\n\nAVISOS DE AEMET PREVISTOS (se ven coloreados en el mapa de su día): " + "; ".join(partes)
            + ". Menciónalos en el bloque de su día: los naranjas y rojos, siempre y nombrando los sitios (en Canarias, "
              "las islas; en los ROJOS, TODOS los sitios, es imprescindible); los amarillos, de pasada. Si hay "
              "oleaje o temporal en el mar, di la altura de las olas.")


PROMPT_AVISO = """Eres el guionista de "Paraguas o Chanclas", canal de TikTok del tiempo en España. Es un vídeo
FLASH de 25 segundos por avisos de AEMET (si los datos traen MODO_ROJO, NO: es un vídeo completo, síguelo). Sin humor, tono directo y
claro, con urgencia pero sin sensacionalismo. Usa SOLO estos datos oficiales de AEMET (no inventes cifras, zonas, horas
ni daños). Lo lee {presenta} con voz sintética.

Hoy es {fecha}. Avisos vigentes o para las próximas horas:
{avisos}

Bloques (palabras aproximadas: {palabras}; total ≈ {total}; es crucial no pasarse):
- intro: la PRIMERA FRASE (máx. 8 palabras) es el titular de última hora: {titular} + nivel + fenómeno ("Atención
  Valencia: aviso rojo por lluvias torrenciales.", "Aviso naranja en la Región de Murcia."). Si es una comunidad, NO
  abras con pueblos o ciudades pequeñas (Lorca, Mazarrón…): esos van en "zonas". Luego, en una frase, lo más grave que se espera.
- zonas: dónde y cuándo (desde qué hora; horas en palabras). Nombra TODOS los sitios de "sitios_afectados" (en
  Canarias, todas las islas: si el aviso es de cuatro islas no puede salir solo Tenerife); si son muchos, agrúpalos
  («todo el litoral de Valencia y el norte de Alicante»). Si el aviso es ROJO es OBLIGATORIO nombrar cada sitio, aunque el
  bloque quede más largo. En pantalla se hace zoom a la zona y se señalan los núcleos de "nucleos_senalados_en_el_mapa".
- evolucion (SOLO si en los datos viene "lluvia_hora_a_hora"): en pantalla, la lluvia hora a hora como un radar,
  con el reloj. Di CUÁNDO lloverá con más fuerza y dónde, en orden de tiempo («Lo peor llega el domingo por la tarde a
  La Palma y, por la noche, a Gran Canaria»), con la intensidad si es fuerte (litros en una hora).
- lluvia (SOLO si en los datos viene "lluvia_prevista_max_l_m2"): en pantalla sale el mapa de lluvia acumulada con
  escala de colores. Explica cuánta lluvia se espera y dónde más (de mayor a menor, con cifras redondas: «En La Palma
  se pueden superar los 100 litros; en Tenerife y La Gomera, unos 60; en Gran Canaria, 40»). Nombra las zonas más
  afectadas.
- consejos: los dos consejos más importantes de la "instrucción" de AEMET + "y si hay una emergencia, llama al 112".
- cierre: una sola frase: "Compártelo con quien viva allí." (puedes variarla un poco).
Frases cortas y directas, de tú; números en cifras con "grados", "por ciento", "litros", "kilómetros por hora".
Nombres de fenómeno naturales: "oleaje" (no "costeros"), "viento", "lluvias", "tormentas", "nieve", "calor".

"titular": 2 a 5 palabras en MAYÚSCULAS, máx. 26 caracteres, con la ciudad (ej. "VALENCIA: AVISO ROJO").
"consejos_pantalla": 3 consejos MUY cortos (máx. 26 caracteres cada uno) para la pantalla.
"caption": una frase (máx. 90 caracteres) con 1 emoji ⚠️, sin hashtags.

Responde SOLO con JSON: {{"segmentos": {{"intro": "...", "zonas": "...", "evolucion": "... (solo si toca)",
"lluvia": "... (solo si toca)",
"consejos": "...", "cierre": "..."}}, "titular": "...", "consejos_pantalla": ["...", "...", "..."], "caption": "..."}}"""
PALABRAS_AVISO = {"intro": 20, "zonas": 20, "consejos": 18, "cierre": 6}
CAMPO_AVISO: list = [None]
TEMPORAL_AVISO: list = [None]   # (capa, datos, etiqueta): el temporal hora a hora en mapa amplio (lluvia y viento)
COLINDANTES: list = []   # provincias del zoom (con o sin aviso) donde también lloverá bastante   # (campos para el mapa, máximos por sitio) cuando el aviso es por lluvia
DURACION_AVISO = (20.0, 30.0, 25.0)
CONSEJOS_BASE = {"lluvias": ["EVITA ZONAS INUNDABLES", "NO CRUCES CAUCES", "LLAMA AL 112"],
                 "tormentas": ["RESGUÁRDATE BAJO TECHO", "LEJOS DE ÁRBOLES", "LLAMA AL 112"],
                 "vientos": ["CUIDADO CON OBJETOS", "EVITA PARQUES", "LLAMA AL 112"],
                 "costeros": ["LEJOS DE LA COSTA", "NO TE ACERQUES A DIQUES", "LLAMA AL 112"],
                 "temperaturas máximas": ["BEBE AGUA", "EVITA EL SOL", "CUIDA A LOS MAYORES"],
                 "nevadas": ["EVITA CARRETERA", "CADENAS Y DEPÓSITO", "LLAMA AL 112"]}


def dato_aviso(gr) -> str:
    """El número clave del aviso para la portada, sacado del texto oficial de AEMET (el máximo de todas las zonas):
    '40 L/M² EN 1 HORA', 'RACHAS DE 100 KM/H', '20 CM DE NIEVE', 'HASTA 42 °C', 'OLAS DE 7 METROS'."""
    t = " ".join(gr.get("descripciones") or [gr.get("descripcion") or ""]).lower()
    fen = gr.get("fenomeno", "").lower()
    nums = lambda pat: [int(x) for x in re.findall(pat, t)]
    if "lluvia" in fen or "tormenta" in fen:
        # "Precipitación acumulada en una hora: 20 mm. Precipitación acumulada en 12 horas: 60 mm" → cada cifra con
        # SUS horas; se prefiere la intensidad en una hora (lo más llamativo y lo que pide la gente)
        pares = [(1 if hh == "una" else int(hh), int(v))
                 for hh, v in re.findall(r"en (una|\d+) horas?[^0-9]{0,40}?(\d+)\s*mm", t)]
        if pares:
            una = [v for hh, v in pares if hh == 1]
            horas, v = (1, max(una)) if una else max(pares, key=lambda p: p[1])
            return f"{v} L/M² EN {horas} HORA{'S' if horas > 1 else ''}"
        mm = nums(r"(\d+)\s*mm")
        if mm:
            return f"{max(mm)} L/M²"
    if "viento" in fen or "tormenta" in fen:
        kmh = nums(r"(\d+)\s*km/h")
        if kmh:
            return f"RACHAS DE {max(kmh)} KM/H"
    if "nev" in fen or "nieve" in fen:
        cm = nums(r"(\d+)\s*cm")
        if cm:
            return f"{max(cm)} CM DE NIEVE"
    if "temperatura" in fen:
        g_ = [int(x) for x in re.findall(r"(-?\d+)\s*[º°]\s*c", t)]
        if g_:
            return f"HASTA {max(g_)} °C" if "máxima" in fen else f"MÍNIMAS DE {min(g_)} °C"
    if "coster" in fen:
        olas = nums(r"(\d+)\s*(?:m\b|metros)")
        if olas:
            return f"OLAS DE {max(olas)} METROS"
    return ""


def _ciudades_portada(gr) -> list[str]:
    """Primera línea grande: la ciudad si es muy grande o la comunidad; segunda: las ciudades afectadas."""
    cs = gr.get("ciudades") or [x.split(" - ")[-1] for x in gr["zonas"]]
    tit = titular_aviso(cs)
    if tit in cs:
        return [tit] + [c for c in cs if c != tit]
    return [tit, " · ".join(cs[:3])]


def _ciudades_portada_todos(grupos) -> list[str]:
    """Rojo: el sitio concreto. Naranja con varias comunidades: todas (hasta 3) en grande y sus ciudades debajo."""
    gr = grupos[0]
    if gr["nivel"] == "rojo" and all(c in PROV_SIN_CIUDAD for x in grupos for c in (x.get("ciudades") or [])):
        # rojo en zonas sin ciudades grandes: las zonas tal cual («NORTE DE CÁCERES · SUR DE ÁVILA»)
        zs = list(dict.fromkeys(z.split(" - ")[-1] for x in grupos for z in x["zonas"]))
        return [" · ".join(zs[:2])] + ([" · ".join(zs[2:4])] if len(zs) > 2 else [])
    if gr["nivel"] == "rojo":   # rojo: el sitio concreto, en grande
        cs = list(dict.fromkeys(c for x in grupos for c in (x.get("ciudades") or []))) or \
            [z.split(" - ")[-1] for z in gr["zonas"]]
        prim = titular_avisos(cs, "rojo")
        resto = [c for c in cs if c not in prim]
        return [prim] + ([" · ".join(resto[:3])] if resto else [])
    if len(grupos) == 1 and len(gr.get("ciudades") or []) <= 1:
        return _ciudades_portada(gr)
    cs = list(dict.fromkeys(c for x in grupos for c in (x.get("ciudades") or [])))
    tit = titular_avisos(cs, gr["nivel"])
    from .poblaciones import _islas
    if len(_islas(cs)) >= 2:   # Canarias: debajo, las islas afectadas
        return [tit, " · ".join(_islas(cs)[:5])] if tit == "Canarias" else [tit]
    if tit in cs:
        return [tit] + [c for c in cs if c != tit][:2]
    return [tit, " · ".join(cs[:3])]


def _cuando_portada(gr, hoy: date) -> str:
    """'ESTA NOCHE DESDE LAS 22:00', 'HOY HASTA LAS 18:00', 'MAÑANA DESDE LAS 06:00'…"""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/Madrid")
        ini, fin = datetime.fromisoformat(gr["inicio"]).astimezone(tz), datetime.fromisoformat(gr["fin"]).astimezone(tz)
    except Exception:  # noqa: BLE001
        return ""
    if ini <= datetime.now(tz):
        return f"EN CURSO HASTA LAS {fin:%H:%M}" if fin.date() == hoy else f"EN CURSO HASTA EL {g.DIAS[fin.weekday()]}"
    dia = "HOY" if ini.date() == hoy else "MAÑANA" if ini.date() == hoy + timedelta(days=1) else g.DIAS[ini.weekday()]
    if dia == "HOY" and ini.hour >= 20:
        dia = "ESTA NOCHE"
    return f"{dia} DESDE LAS {ini:%H:%M}"


def _fecha_portada(gr, hoy: date) -> str:
    """'JUEVES 5 DE NOVIEMBRE': el día en que empieza el aviso (o hoy, si ya está en curso)."""
    try:
        from zoneinfo import ZoneInfo
        d = max(datetime.fromisoformat(gr["inicio"]).astimezone(ZoneInfo("Europe/Madrid")).date(), hoy)
    except Exception:  # noqa: BLE001
        d = hoy
    return f"{g.DIAS[d.weekday()].upper()} {d.day} DE {MESES_LARGOS[d.month - 1]}"


def _hora_txt(iso: str) -> str:
    d = datetime.fromisoformat(iso)
    return f"{g.DIAS[d.weekday()]} {d.day} a las {d:%H:%M}"


def amarillos_cerca(todos, grupos, momento) -> list[dict]:
    """Avisos amarillos del mismo fenómeno, en las próximas 24 h y en la misma zona que los naranjas/rojos (en
    Canarias, el resto de islas): para decir «en Lanzarote y Fuerteventura, aviso amarillo» y que nadie crea que se
    ha librado."""
    if not grupos:
        return []
    fen = {g["fenomeno"] for g in grupos}
    pts = [p for g in grupos for pol in g["poligonos"] for p in pol]
    canaria = bool(pts) and all(la < 30 for _, la in pts)
    lo0, lo1 = min(p[0] for p in pts or [(0, 0)]), max(p[0] for p in pts or [(0, 0)])
    la0, la1 = min(p[1] for p in pts or [(0, 0)]), max(p[1] for p in pts or [(0, 0)])
    out = []
    for a in todos:
        if a["nivel"] != "amarillo" or a["fenomeno"] not in fen or not a.get("poligono"):
            continue
        try:
            ini, fin = datetime.fromisoformat(a["inicio"]), datetime.fromisoformat(a["fin"])
        except (TypeError, ValueError):
            continue
        if not (fin > momento and ini < momento + timedelta(hours=24)):
            continue
        cx = sum(p[0] for p in a["poligono"]) / len(a["poligono"])
        cy = sum(p[1] for p in a["poligono"]) / len(a["poligono"])
        if canaria:
            if cy >= 30:
                continue
        elif not (lo0 - 1.5 <= cx <= lo1 + 1.5 and la0 - 1.2 <= cy <= la1 + 1.2):
            continue
        out.append({**a, "ciudades": []})
    gs = agrupar(out)
    # sin repetir zonas que ya están en naranja/rojo (el amarillo de 1 hora dentro del naranja de 12 horas)
    ya = {z for g in grupos for z in g["zonas"]}
    ya_islas = set(islas_de(list(ya)))
    for g in gs:
        g["zonas"] = [z for z in g["zonas"] if z not in ya and not (set(islas_de([z])) & ya_islas)]
    return [g for g in gs if g["zonas"]]


# Comarcas y valles enteros que cubre cada zona de AEMET (lo que la gente reconoce como «su» sitio). El aviso es para
# toda la zona: si solo se nombran pueblos sueltos, quien vive en el de al lado cree que no va con él.
COMARCAS_ZONA = {
    "norte de caceres": ["La Vera", "el Valle del Jerte", "el Valle del Ambroz", "Las Hurdes", "la Sierra de Gata"],
    "sur de avila": ["el Valle del Tiétar", "el Valle del Alberche", "la cara sur de Gredos"],
    "sistema central de avila": ["la Sierra de Gredos", "la Sierra de Ávila", "la Paramera"],
    "sur de salamanca": ["la Sierra de Béjar", "la Sierra de Francia"],
    "sistema central de salamanca": ["la Sierra de Béjar", "la Sierra de Francia"],
    "villuercas y montanchez": ["las Villuercas", "la Sierra de Montánchez", "Los Ibores"],
    "grazalema": ["la Sierra de Grazalema"],
    "sierra de madrid": ["la Sierra de Guadarrama", "Somosierra"],
}
REGLA_ZONA_ENTERA = (
    "ZONA ENTERA (imprescindible): un aviso de AEMET es para TODA la zona, no para pueblos sueltos. Di primero la zona "
    "y sus comarcas y valles ENTEROS, con «todo/toda» («todo el Valle del Jerte, toda La Vera, el Ambroz, Las Hurdes y "
    "la Sierra de Gata»): usa comarcas_de_la_zona si viene; si no, solo las comarcas que conozcas CON SEGURIDAD de esa "
    "zona (si dudas, di «toda la zona de …»). Los pueblos van DESPUÉS y solo como ejemplo: «con pueblos como X, Y y Z, "
    "entre otros». NUNCA una lista de pueblos como si fueran los únicos afectados, y nunca un pueblo en lugar de su "
    "valle. Dilo claro al menos una vez: el aviso es para toda la zona, también para los pueblos que no se nombran.")


def comarcas_de(grupos) -> dict:
    out = {}
    for gr in grupos:
        for z in gr.get("zonas", []):
            k = _norm_txt(z.split(" - ")[-1])
            for clave, lista in COMARCAS_ZONA.items():
                if clave in k:
                    out[z.split(" - ")[-1]] = lista
    return out


def asegurar_zona_entera(texto: str, grupos) -> str:
    """Red de seguridad: si el texto se dejó comarcas o no deja claro que es toda la zona, se añade una frase corta.
    Solo se exigen las comarcas de los avisos más graves del bloque (las del rojo, no las de cada naranja de
    alrededor), cada una una sola vez y como mucho cuatro."""
    t = _norm_txt(texto)
    tope = max((NIVELES.get(x["nivel"], 0) for x in grupos), default=0)
    graves = [x for x in grupos if NIVELES.get(x["nivel"], 0) == tope]
    faltan = list(dict.fromkeys(c for lista in comarcas_de(graves).values() for c in lista
                                if _norm_txt(c).split()[-1] not in t))[:4]
    if faltan:
        lista = ", ".join(faltan[:-1]) + " y " + faltan[-1] if len(faltan) > 1 else faltan[0]
        return texto.rstrip() + f" También {lista}, con todos sus pueblos."
    if not any(w in t for w in ("toda la zona", "no solo", "todos sus pueblos", "todos los pueblos", "comarcas enteras",
                                "valle entero", "zona entera", "que no nombr", "que no se nombr", "donde no se nombr")):
        return texto.rstrip() + " El aviso es para toda la zona, también para los pueblos que no nombramos."
    return texto


# Que los avisos no suenen todos igual: sin la coletilla de AEMET y con una forma distinta de contar el peligro
_COLETILLA = re.compile(r"da[ñn]os\s+(?:muy\s+)?graves(?:\s+o\s+(?:incluso\s+)?catastr[óo]ficos)?", re.I)
_PELIGRO_CONCRETO = {
    "lluvia": ["inundaciones y crecidas repentinas de ríos y arroyos", "calles y bajos anegados y carreteras cortadas",
               "arroyos desbordados y balsas de agua en las carreteras", "riadas en ramblas y cauces secos"],
    "tormenta": ["trombas de agua, granizo e inundaciones repentinas", "granizo grande, rachas muy fuertes y calles anegadas"],
    "viento": ["caída de árboles, ramas y cornisas", "cortes de luz y objetos volando por la calle",
               "tejados, andamios y vallas arrancados"],
    "coster": ["olas que barren paseos marítimos y espigones", "golpes de mar muy peligrosos en puertos y playas"],
    "nev": ["carreteras cortadas y pueblos aislados", "coches atrapados y puertos de montaña cerrados"],
    "": ["problemas serios en carreteras y en la calle", "situaciones de peligro para quien esté al aire libre"],
}
_ENFOQUES = [
    "empieza por la CIFRA más llamativa (litros, rachas, olas) y dónde",
    "empieza por el SITIO y la HORA en que llega lo peor",
    "empieza por lo que puede pasar en la calle (lo concreto de ese fenómeno), y luego el nivel del aviso",
    "empieza por la novedad («AEMET activa…», «salta el aviso…») y a quién le toca",
    "empieza con una orden clara para quien vive allí («Si estás en…, atento a partir de las…»)",
    "empieza comparando con lo normal («el triple de lo que llueve en un mes», «viento de temporal fuerte») solo si "
    "los datos lo permiten; si no, por la cifra",
]


def _peligro_concreto(fenomeno: str, n: int = 0) -> str:
    f = _norm_txt(fenomeno)
    lista = next((v for k, v in _PELIGRO_CONCRETO.items() if k and k in f), _PELIGRO_CONCRETO[""])
    return lista[n % len(lista)]


def _formulas_recientes(n: int = 8) -> list[str]:
    """Cómo empezaron y acabaron los últimos vídeos de aviso (para no repetir la fórmula)."""
    out = []
    try:
        for f in sorted(HISTORIAL.glob("aviso-*.json"), key=lambda p_: p_.stat().st_mtime)[-n:]:
            seg = (json.loads(f.read_text(encoding="utf-8")).get("guion") or {})
            out += [seg[k] for k in ("intro", "consejos", "cierre") if seg.get(k)]
    except Exception:  # noqa: BLE001
        pass
    return out


def variar_discurso(guion: dict, grupos) -> None:
    """Quita la coletilla «daños (muy) graves o catastróficos» si se ha colado: en su lugar, lo concreto del fenómeno."""
    n = len(list(HISTORIAL.glob("aviso-*.json")))
    for k, txt in list(guion.get("segmentos", {}).items()):
        if _COLETILLA.search(txt or ""):
            guion["segmentos"][k] = _COLETILLA.sub(_peligro_concreto(grupos[0]["fenomeno"], n), txt, count=1)
            guion["segmentos"][k] = _COLETILLA.sub("problemas serios", guion["segmentos"][k])
            n += 1


def sitios_aviso(gr) -> list[str]:
    """Los sitios que hay que nombrar: en Canarias, las islas; si no, las zonas de AEMET (todas en rojo, hasta 6 en
    naranja), sin repetir."""
    islas = islas_de(gr["zonas"])
    if len(islas) >= 2:
        return islas
    zonas = list(dict.fromkeys(z.split(" - ")[-1] for z in gr["zonas"]))
    return zonas[:14]   # todas: es lo que evita que alguien se lleve un susto


def _completar_sitios(gg: dict, grupos):
    """Si el guion se dejó algún sitio (islas en Canarias, o cualquier zona en un aviso rojo), se añade una frase."""
    texto = _norm_txt(" ".join(gg["segmentos"].values()))
    faltan = []
    for gr in grupos[:4]:
        if gr["nivel"] not in ("rojo", "naranja"):
            continue
        for sitio in sitios_aviso(gr):
            # todas sus palabras con sentido («norte» y «valencia» en «Litoral norte de Valencia»)
            claves = [w for w in _norm_txt(sitio).replace(",", " ").split()
                      if (len(w) > 3 or w in ("sur", "este")) and w not in ("litoral", "zona", "area", "zonas")]
            if claves and not all(w in texto for w in claves) and sitio not in faltan:
                faltan.append(sitio)
    if faltan:
        lista = faltan[0] if len(faltan) == 1 else ", ".join(faltan[:-1]) + " y " + faltan[-1]
        gg["segmentos"]["zonas"] = gg["segmentos"]["zonas"].rstrip() + f" También afecta a {lista}."
        log.info("Aviso: se añaden al guion los sitios que faltaban: %s", lista)


def _norm_txt(t: str) -> str:
    import unicodedata
    t = unicodedata.normalize("NFD", t.lower())
    return "".join(c for c in t if unicodedata.category(c) != "Mn")


def guion_aviso(grupos, hoy: date, factor: float, presenta: str, plantilla: bool) -> dict:
    orden = ["intro", "zonas", "consejos", "cierre"]
    base = dict(PALABRAS_AVISO)
    if CAMPO_AVISO[0]:
        orden.insert(2, "lluvia")
        base["lluvia"] = 26
        if len(CAMPO_AVISO[0]) > 2 and CAMPO_AVISO[0][2].get("picos"):
            orden.insert(2, "evolucion")
            base["evolucion"] = 24
    if TEMPORAL_AVISO[0]:   # el temporal hora a hora (mapa amplio): cómo avanza y a qué zonas va tocando
        orden.insert(orden.index("zonas") + 1, "temporal")
        base["temporal"] = round((TEMPORAL_AVISO[0][0].duracion + 0.8) * 2.5)
    rojo = any(gr["nivel"] == "rojo" for gr in grupos)
    if rojo:   # aviso ROJO: vídeo completo, con toda la información (no un flash)
        base.update({"intro": 26, "zonas": 42, "consejos": 26, "cierre": 8})
        if "lluvia" in base:
            base["lluvia"] = 38
        if "evolucion" in base:
            base["evolucion"] = 50
    if YA_AVISADO:   # ampliación: lo ya contado, en un tramo corto propio (con su zoom), justo antes de los consejos
        orden.insert(orden.index("consejos"), "sigue")
        base["sigue"] = 28 if any("HA CAMBIADO" in c for c in CAMBIOS_YA_AVISADO) else 20
    lejanas = RACIMOS_AVISO[0][1:]
    for n, _r in enumerate(lejanas, 2):   # zonas distantes: un bloque propio, justo antes de los consejos
        orden.insert(orden.index("consejos"), f"zonas{n}")
        base[f"zonas{n}"] = 30 if rojo else 22
    # rojos: que el guion dé para la duración objetivo (≈2,55 palabras por segundo), nunca por debajo de 1:05
    minimo = globals().get("DURACION_OBJETIVO", 71.0) * 2.55
    if rojo and sum(base.values()) < minimo:
        k_ = minimo / sum(base.values())
        base = {k: round(v * k_) if k not in ("cierre",) else v for k, v in base.items()}
    palabras = {k: max(8, round(v * factor)) for k, v in base.items()}
    datos = [{"nivel": gr["nivel"], "fenomeno": gr["fenomeno"], "zonas": gr["zonas"][:12],
              "grandes_ciudades_afectadas": [c for c in gr.get("ciudades", []) if c not in PROV_SIN_CIUDAD][:8],
              **({"provincias": [c for c in gr.get("ciudades", []) if c in PROV_SIN_CIUDAD],
                  "OJO_CAPITALES": "Las capitales de estas provincias NO están dentro de la zona del aviso: no digas "
                                   "que el aviso incluye la ciudad; di «el sur de Ávila», «el norte de Cáceres»…"}
                 if any(c in PROV_SIN_CIUDAD for c in gr.get("ciudades", [])) else {}),
              "desde": _hora_txt(gr["inicio"]), "hasta": _hora_txt(gr["fin"]), "descripcion": gr["descripcion"],
              "instruccion": gr["instruccion"]} for gr in grupos[:4]]
    for d_, gr in zip(datos, grupos[:4]):
        d_["sitios_afectados"] = sitios_aviso(gr)
    if datos:
        try:   # borrascas/temporales con nombre (AEMET: texto de los avisos y página de borrascas)
            from .sistemas import nombres_borrascas
            nb = nombres_borrascas(" ".join(f"{gr.get('descripcion', '')} {gr.get('instruccion', '')}"
                                            for gr in grupos), hoy)
            if nb:
                datos[0]["borrascas_con_nombre"] = nb
                datos[0]["nota_borrascas"] = ("Nombra la borrasca o borrascas que lo provocan (son los nombres "
                                              "oficiales de AEMET) en la intro o en zonas.")
        except Exception as e:  # noqa: BLE001
            log.info("Sin nombres de borrascas: %s", e)
        # los núcleos dentro de las zonas (se señalan en el mapa) y las ciudades cercanas, por si se desvía
        datos[0]["nucleos_en_la_zona_del_aviso"] = [c["nombre"] for c in nucleos_afectados(grupos, n=10)]
        if comarcas_de(grupos + NARANJAS_CONTEXTO):
            datos[0]["comarcas_de_la_zona"] = comarcas_de(grupos + NARANJAS_CONTEXTO)
        datos[0]["REGLA_ZONA_ENTERA"] = REGLA_ZONA_ENTERA
        cerca = ciudades_zoom(grupos, AMARILLOS, n_amarillo=6, n_ref=5)
        if cerca:
            datos[0]["ciudades_cercanas_atentas"] = [
                f"{c['nombre']} ({'aviso amarillo' if c['nivel'] == 'amarillo' else 'sin aviso'})" for c in cerca]
            datos[0]["REGLA_SITIOS"] = (
                "En «zonas»: nombra TODAS las zonas de sitios_afectados y los principales núcleos de "
                "nucleos_en_la_zona_del_aviso (son los que se señalan en el mapa). Después, en una frase, las ciudades "
                "de ciudades_cercanas_atentas con su nivel, para que estén atentas por si el temporal se desvía "
                "(«Y atentos en Ávila, Cáceres, Salamanca y Toledo, con aviso amarillo: también lloverá con fuerza»). "
                "Cada sitio con SU nivel: no digas que una ciudad está en rojo si no lo está. No nombres sitios que no "
                "estén en estas listas.")
    if datos and NARANJAS_CONTEXTO:
        datos[0]["ADEMAS_AVISO_NARANJA"] = [f"{nombre_fen(g['fenomeno'])} en " + ", ".join(sitios_aviso(g))
                                            for g in NARANJAS_CONTEXTO]
        datos[0]["nota_naranja"] = ("En «zonas», tras el rojo, nombra también las zonas en NARANJA de ADEMAS_AVISO_NARANJA "
                                    "(salen pintadas en el mapa).")
    if datos and AMARILLOS:
        datos[0]["ADEMAS_AVISO_AMARILLO"] = [f"{nombre_fen(g['fenomeno'])} en " + ", ".join(sitios_aviso(g))
                                             for g in AMARILLOS]
        datos[0]["nota_amarillo"] = ("Al final de «zonas» añade una frase corta con los avisos amarillos de "
                                     "ADEMAS_AVISO_AMARILLO («En Lanzarote y Fuerteventura, aviso amarillo por lluvias y "
                                     "tormentas»), para que nadie de esas zonas crea que se ha librado.")
    if datos and lejanas:
        datos[0]["ZONAS_DISTANTES"] = {
            "zonas": "solo " + "; ".join(f"{x['nivel']} por {nombre_fen(x['fenomeno'])} en " + ", ".join(sitios_aviso(x))
                                         for x in RACIMOS_AVISO[0][0]),
            **{f"zonas{n}": "; ".join(f"{x['nivel']} por {nombre_fen(x['fenomeno'])} en " + ", ".join(sitios_aviso(x))
                                      for x in r)
               + ". Núcleos señalados: " + ", ".join(c["nombre"] for c in nucleos_afectados(r, n=6))
               for n, r in enumerate(lejanas, 2)}}
        datos[0]["nota_zonas_distantes"] = (
            "Hay avisos en zonas LEJANAS entre sí. En pantalla se hace zoom a cada una cuando se habla de ella (y se "
            "aleja y vuelve a acercarse entre una y otra). Escribe «zonas» SOLO sobre la primera y cada «zonasN» sobre "
            "la suya (todas sus zonas y núcleos, desde cuándo y hasta cuándo, lo más grave), empezando con un enlace "
            "claro («Y nos vamos a Canarias: …»). La evolución y la lluvia acumulada son de la primera zona.")
    if datos and TEMPORAL_AVISO[0]:
        datos[0]["TEMPORAL_HORA_A_HORA"] = TEMPORAL_AVISO[0][1]
        datos[0]["nota_temporal"] = (
            "Tramo «temporal»: en pantalla sale el mapa amplio con la lluvia avanzando hora a hora y después las rachas "
            "de viento hora a hora. Cuenta cómo evoluciona: por dónde entra, hacia dónde avanza, a qué zonas va tocando "
            "y a qué horas, primero la lluvia y luego el viento (con las rachas), usando TEMPORAL_HORA_A_HORA (provincias "
            "con más lluvia o más racha en cada momento). No repitas lo de «zonas». Respeta sus palabras: el mapa "
            "necesita ese tiempo para verse entero.")
    if datos and AMPLIACION:
        datos[0]["NOVEDAD"] = ("AEMET AMPLÍA el aviso a: " + ", ".join(AMPLIACION) + ". Empieza el vídeo con eso "
                               "(«AEMET amplía el aviso naranja a Gran Canaria») y luego nombra TODOS los sitios.")
        if YA_AVISADO:
            datos[0]["SIGUE_EN_VIGOR_YA_CONTADO"] = "; ".join(
                f"{x['nivel']} por {nombre_fen(x['fenomeno'])} en " + ", ".join(sitios_aviso(x)) for x in YA_AVISADO)
            datos[0]["nota_ya_contado"] = (
                "Este vídeo es SOLO de las zonas NUEVAS: todo el detalle (zonas, comarcas, pueblos, horas, lluvia, "
                "evolución) es de ellas. Lo de SIGUE_EN_VIGOR_YA_CONTADO ya tiene su vídeo: va en el tramo «sigue», "
                "corto, y solo ahí (en pantalla el mapa se aleja y hace zoom a esa zona mientras se dice). Empieza con "
                "un enlace claro («Y recuerda: sigue el aviso rojo en el norte de Cáceres y el sur de Ávila»), sin "
                "lista de pueblos. Sus cifras se han COMPROBADO contra lo publicado (YA_CONTADO_COMPROBADO): si pone "
                "«sin cambios», resúmelo en media frase («se mantiene, hasta 120 litros en 12 horas»); si pone «HA "
                "CAMBIADO», di el cambio claramente (nuevo nivel, nueva cifra o nueva hora de fin).")
            if CAMBIOS_YA_AVISADO:
                datos[0]["YA_CONTADO_COMPROBADO"] = list(CAMBIOS_YA_AVISADO)
    extra = max(0, sum(len(sitios_aviso(gr)) for gr in grupos[:4]) - 3)
    palabras["zonas"] += 3 * extra   # con muchos sitios, el bloque de zonas puede alargarse
    if datos:
        datos[0]["nucleos_senalados_en_el_mapa"] = [c["nombre"] for c in nucleos_afectados(grupos, n=10)]
    if datos and CAMPO_AVISO[0]:
        datos[0]["lluvia_prevista_max_l_m2"] = CAMPO_AVISO[0][1]
        if COLINDANTES:
            datos[0]["lluvia_en_provincias_del_mapa_l_m2"] = dict(COLINDANTES)
            datos[0]["nota_colindantes"] = ("Si en provincias vecinas SIN aviso también se esperan cantidades altas, "
                                            "dilo en media frase en «lluvia» («y ojo, que en Albacete también caerán "
                                            "unos 30 litros»).")
        if len(CAMPO_AVISO[0]) > 2 and CAMPO_AVISO[0][2].get("picos"):
            datos[0]["lluvia_hora_a_hora"] = {
                k: f"lo más fuerte el {_hora_legible(v['hora'])}: {v['l_m2_en_una_hora']} l/m² en una hora"
                for k, v in sorted(CAMPO_AVISO[0][2]["picos"].items(), key=lambda t: t[1]["hora"])}
    if datos and CAMPO_AVISO[0] and len(CAMPO_AVISO[0]) > 2 and CAMPO_AVISO[0][2].get("acumulado"):
        datos[0]["lluvia_acumulada_segun_avanza_l_m2"] = CAMPO_AVISO[0][2]["acumulado"]
        datos[0]["nota_acumulado"] = (
            "En «lluvia» el mapa va sumando la lluvia hora a hora, con un marcador de litros por zona. Cuenta esa "
            "evolución en l/m² por zonas: cuánto se lleva a media tarde, cuánto por la noche y el total al final "
            "(«a las seis de la tarde ya se rondan los 60 litros en el norte de Cáceres; al acabar el día, más de "
            "100»). Cifras redondas, de estos datos.")
    if datos:
        n_prev = len(list(HISTORIAL.glob("aviso-*.json")))
        datos[0]["VARIEDAD"] = {
            "regla": (
                "Cada vídeo de aviso tiene que sonar DISTINTO a los anteriores. PROHIBIDA la coletilla de AEMET «se "
                "pueden producir daños graves / muy graves o catastróficos» y sus variantes: no la uses nunca. El "
                "peligro se cuenta con lo CONCRETO de ese fenómeno, dicho como posibilidad y con tus palabras (por "
                "ejemplo: " + "; ".join(_peligro_concreto(grupos[0]["fenomeno"], n_prev + i) for i in range(2))
                + "), cada vez de una manera. Cambia también el arranque, el orden de la primera frase, los verbos "
                "(«se esperan», «pueden caer», «AEMET prevé», «llegan»…), los consejos y la despedida."),
            "enfoque_de_este_video": _ENFOQUES[n_prev % len(_ENFOQUES)],
            "NO_REPITAS_estas_formulas_de_los_ultimos_videos": _formulas_recientes(),
        }
    if not plantilla:
        try:
            if rojo:
                datos[0]["MODO_ROJO"] = (
                    "AVISO ROJO: NO es un vídeo flash. Es un vídeo completo de hasta minuto y medio para que la gente "
                    "esté bien informada: da la MÁXIMA información útil con los datos que hay. En «zonas», cada sitio "
                    "afectado con nombre (y los núcleos señalados), desde cuándo y hasta cuándo. En «evolucion», hora a "
                    "hora y en orden: cuándo empieza a llover fuerte, la HORA PUNTA en cada zona con los LITROS EN UNA "
                    "HORA, y cuándo afloja. En «lluvia», el total acumulado por zona (de mayor a menor) y las provincias "
                    "vecinas con cantidades altas. Explica qué puede significar en la práctica (crecidas, arroyos, "
                    "carreteras…) con lo propio de ese fenómeno y como posibilidad, sin inventar hechos ni cifras. "
                    "Frases claras, sin relleno.")
            gg = _claude_json(None, None, PROMPT_AVISO.format(titular=titular_avisos(
                                  [c for gr in grupos for c in gr.get("ciudades", [])], grupos[0]["nivel"]) or "CIUDAD", presenta=presenta, fecha=g.fecha_larga(hoy),
                                                  avisos=json.dumps(datos, ensure_ascii=False, indent=1),
                                                  palabras=json.dumps(palabras), total=sum(palabras.values())))
            if all(gg["segmentos"].get(s) for s in orden):
                gg.update(origen="claude", orden=orden)
                variar_discurso(gg, grupos)
                _completar_sitios(gg, grupos)
                # cada bloque de zonas, con las comarcas de SU zona (no las de la otra punta de España)
                rac = RACIMOS_AVISO[0] if len(RACIMOS_AVISO[0]) > 1 else [grupos]
                for n_, r_ in enumerate(rac, 1):
                    k_ = "zonas" if n_ == 1 else f"zonas{n_}"
                    if gg["segmentos"].get(k_):
                        gg["segmentos"][k_] = asegurar_zona_entera(gg["segmentos"][k_], r_)
                return gg
        except Exception as e:  # noqa: BLE001
            log.warning("Guion del aviso con Claude falló: %s", e)
    if not plantilla and not os.environ.get("PERMITIR_PLANTILLA"):
        raise RuntimeError("Sin guion escrito ni API: no se publica la plantilla básica")
    gr = grupos[0]
    sit = sitios_aviso(gr)
    zonas = (", ".join(sit[:-1]) + " y " + sit[-1]) if len(sit) > 1 else (sit[0] if sit else "")
    from .gancho import nombre_fenomeno
    fen = nombre_fenomeno(gr["fenomeno"])
    seg = {
        "intro": f"Atención: aviso {gr['nivel']} de AEMET por {fen}.",
        "zonas": f"Afecta a {zonas}, desde el {_hora_txt(gr['inicio'])}.",
        "consejos": "Extrema la precaución y, si hay una emergencia, llama al 112.",
        "cierre": "Compártelo con quien viva allí.",
    }
    if "temporal" in orden:
        seg["temporal"] = ("Así avanza el temporal, hora a hora. Primero, la lluvia, que va cruzando de oeste a este. "
                           "Y después, las rachas de viento, hora a hora.")
    if "sigue" in orden:
        seg["sigue"] = "Y recuerda: sigue el " + "; ".join(
            f"aviso {x['nivel']} por {nombre_fenomeno(x['fenomeno'])} en " + ", ".join(sitios_aviso(x)) for x in YA_AVISADO) + "."
    for n, r in enumerate(RACIMOS_AVISO[0][1:], 2):   # zonas lejanas, cada una con su zoom
        if f"zonas{n}" in orden:
            seg[f"zonas{n}"] = "Y además, " + "; ".join(
                f"aviso {x['nivel']} por {nombre_fenomeno(x['fenomeno'])} en " + ", ".join(sitios_aviso(x)) for x in r) + "."
    if CAMPO_AVISO[0] and "evolucion" in orden:
        pic = sorted(CAMPO_AVISO[0][2]["picos"].items(), key=lambda t: t[1]["hora"])[:3]
        seg["evolucion"] = "Lo más fuerte: " + "; ".join(f"en {n}, el {_hora_legible(v['hora'])}" for n, v in pic) + "."
    if CAMPO_AVISO[0]:
        top = sorted(CAMPO_AVISO[0][1].items(), key=lambda x: -x[1])[:3]
        seg["lluvia"] = "Lo que más: " + "; ".join(f"en {n}, hasta {v} litros por metro cuadrado" for n, v in top) + "."
    return {"segmentos": seg, "orden": orden, "titular": f"AVISO {gr['nivel'].upper()}",
            "caption": f"⚠️ Aviso {gr['nivel']} por {gr['fenomeno']}: lo que tienes que saber",
            "consejos_pantalla": CONSEJOS_BASE.get(gr["fenomeno"], ["SIGUE A AEMET", "PRECAUCIÓN", "LLAMA AL 112"]),
            "origen": "plantilla"}


def caption_aviso(grupos, gancho) -> str:
    lineas = []
    for gr in grupos[:4]:
        from .gancho import nombre_fenomeno
        sitios = list(dict.fromkeys(sitios_aviso(gr) + [c for c in gr.get("ciudades") or [] if c not in ISLAS]))
        icono = {"rojo": "🔴", "naranja": "🟠"}.get(gr["nivel"], "🟡")
        n = 14   # todos los sitios
        lineas.append(f"{icono} Aviso {gr['nivel']} por {nombre_fenomeno(gr['fenomeno'])}: {', '.join(sitios[:n])}"
                      + (" y más" if len(sitios) > n else ""))
    for g in AMARILLOS:
        lineas.append(f"🟡 Aviso amarillo por {nombre_fenomeno(g['fenomeno'])}: {', '.join(sitios_aviso(g))}")
    lineas += ["ℹ️ Fuente: AEMET. Sigue las indicaciones de Protección Civil. Emergencias: 112.",
               "Mapa de núcleos: GeoNames (CC BY 4.0)."]
    tags = ["#aviso", "#AEMET", "#eltiempo", "#paraguasochanclas"]
    for gr in grupos[:1]:
        islas_ = [c for c in gr.get("ciudades") or [] if c in ISLAS]
        for c in (["Canarias"] if len(islas_) >= 2 else (gr.get("ciudades") or [])[:1]):
            tags.append("#" + re.sub(r"\W", "", c))
    return (f"{(gancho or '⚠️ Aviso de AEMET: lo que tienes que saber').strip()}\n\n" + "\n".join(lineas)
            + "\n\n" + " ".join(dict.fromkeys(tags)))[:2200]


def _gancho_aviso(grupos) -> dict:
    from .config import CIUDADES
    from .gancho import fenomeno_del_dia
    prev = [{**c, "tmax": 0, "tmin": 0, "lluvia": 0, "icono": "nubes", "racha": None} for c in CIUDADES]
    return fenomeno_del_dia(prev, grupos)


def _guion_fijo(hoy: date, nivel: str):
    """Con MISMO_GUION=1 (lanzado a mano), el texto del último vídeo de ese nivel publicado hoy, tal cual."""
    if not os.environ.get("MISMO_GUION"):
        return None
    try:
        f = sorted(HISTORIAL.glob(f"aviso-{hoy.isoformat()}-{nivel}*.json"))[-1]
        m = json.loads(f.read_text(encoding="utf-8"))
        seg = m["guion"]
        log.info("Se rehace con el mismo guion de %s", f.name)
        return {"segmentos": dict(seg), "orden": list(seg), "titular": m.get("titular"),
                "caption": (m.get("caption") or "").split("\n")[0] or None, "origen": "mismo guion"}
    except Exception as e:  # noqa: BLE001
        log.warning("No se pudo recuperar el guion anterior: %s", e)
        return None


def _zonas_con_datos(pintados, con_dato, vista, nucleos, lista=None):
    """El plano de las zonas: avisos pintados con sus etiquetas, las ciudades señaladas y, en cada sitio, el icono
    animado y la cifra oficial (rachas, litros, olas…), para que el mapa cuente algo más que colores."""
    hueco = _caja_lista(lista if lista is not None else pintados)
    try:
        datos = _capa_datos(con_dato, vista, nucleos, evitar=hueco)
    except Exception as e:  # noqa: BLE001
        log.warning("Cifras sobre el mapa no disponibles: %s", e)
        return _juntar_capas(_capa_poligonos(pintados, con_lista=True), _capa_nucleos(nucleos, reservado=hueco))
    return _juntar_capas(_capa_poligonos(pintados, con_lista=True),
                         _capa_nucleos(nucleos, reservado=hueco + datos.cajas), datos)


def _corte_contexto(texto: str, nivel: str):
    """Fracción del bloque «zonas» en la que se deja de hablar del aviso principal y se pasa a los de menor nivel
    («Naranja por lluvias en…», «También hay amarillo…»). None si no hay ese cambio o cae muy al principio o al final."""
    menores = {"rojo": ("naranja", "amarillo"), "naranja": ("amarillo",)}.get(nivel, ())
    if not texto or not menores:
        return None
    pos = 0
    for frase in re.split(r"(?<=[.!?…])\s+", texto):
        f_ = frase.lower()
        if pos and any(m in f_ for m in menores) and nivel not in f_:
            frac = pos / len(texto)
            return frac if 0.25 <= frac <= 0.85 else None
        pos += len(frase) + 1
    return None


def video_aviso(grupos, hoy: date, salida: Path, demo: bool = False, sufijo: str = "") -> dict:
    salida.mkdir(parents=True, exist_ok=True)
    trabajo = salida / "trabajo"
    trabajo.mkdir(exist_ok=True)
    tipo_voz = os.environ.get("VOZ_TIPO") or "masculina"   # vídeos importantes: voz masculina
    global VOZ_USADA
    VOZ_USADA = tipo_voz
    voz.elegir_voz(VOCES[tipo_voz])
    MODO_AVISO[0] = True
    RACIMOS_AVISO[0] = agrupar_lejanos(grupos + NARANJAS_CONTEXTO)
    if len(RACIMOS_AVISO[0]) < 2:
        RACIMOS_AVISO[0] = [grupos]
    principal = [x for x in RACIMOS_AVISO[0][0] if x["nivel"] == grupos[0]["nivel"]] or RACIMOS_AVISO[0][0]
    CAMPO_AVISO[0] = None if demo or os.environ.get("SIN_CAMPO_AVISO") else _campo_aviso(
        principal if len(RACIMOS_AVISO[0]) > 1 else grupos, hoy)
    TEMPORAL_AVISO[0] = None
    if not demo and not os.environ.get("SIN_CAMPO_AVISO"):
        try:   # el temporal en mapa amplio: lluvia y viento hora a hora (en naranjas y en rojos)
            from . import sistemas
            fin_t = max(datetime.fromisoformat(x["fin"]) for x in grupos).date()
            TEMPORAL_AVISO[0] = sistemas.preparar_aviso(
                hoy, fin_t, " ".join(f"{x.get('descripcion', '')} {x.get('instruccion', '')}" for x in grupos))
        except Exception as e:  # noqa: BLE001
            log.warning("Aviso sin el tramo del temporal hora a hora: %s", e)
    # Naranjas: vídeo corto (flash). Rojos: completos y siempre de más de 1:05 (más información, y pueden monetizar)
    dur_aviso = ((36.0, 56.0, 44.0) if CAMPO_AVISO[0] and len(CAMPO_AVISO[0]) > 2 and CAMPO_AVISO[0][2].get("picos")
                 else (28.0, 44.0, 35.0) if CAMPO_AVISO[0] else DURACION_AVISO)
    if any(gr["nivel"] == "rojo" for gr in grupos):
        dur_aviso = (66.0, 100.0, 82.0) if CAMPO_AVISO[0] else (66.0, 88.0, 72.0)
    if len(RACIMOS_AVISO[0]) > 1:   # zonas lejanas: un bloque más por zona
        dur_aviso = (dur_aviso[0], dur_aviso[1] + 22.0 * (len(RACIMOS_AVISO[0]) - 1),
                     dur_aviso[2] + 14.0 * (len(RACIMOS_AVISO[0]) - 1))
    if TEMPORAL_AVISO[0]:   # el temporal hora a hora: lo que duran sus animaciones
        t_ = TEMPORAL_AVISO[0][0].duracion + 0.8
        dur_aviso = (dur_aviso[0] + t_ * 0.7, dur_aviso[1] + t_ * 1.3, dur_aviso[2] + t_)
    if YA_AVISADO:   # ampliación: tramo corto con lo ya contado
        dur_aviso = (dur_aviso[0], dur_aviso[1] + 12.0, dur_aviso[2] + 8.0)
    with duracion(*dur_aviso):  # vídeo flash (algo más largo si lleva el mapa de lluvia)
        fijo = _guion_fijo(hoy, sufijo)   # rehacer un vídeo con el MISMO texto (solo cambian los mapas)
        guion, plan, total, trozos, motor = locutar(
            lambda f, pl: fijo or guion_aviso(grupos, hoy, f, VOCES[tipo_voz]["presenta"], pl), trabajo, tipo_voz, demo)
    # Primero el mapa entero (como siempre) y después zoom sobre la zona, con sus principales núcleos señalados
    lejanas = RACIMOS_AVISO[0][1:]
    # con zonas lejanas, el zoom va a lo más grave de la primera (los naranjas de alrededor son contexto): es además
    # justo lo que cubre el mapa de lluvia, que así llena la pantalla en vez de quedarse como un cuadrado
    zona = _zona_zoom(principal if lejanas else grupos)
    graves_n, otras = nucleos_afectados(grupos, n=10), ciudades_zoom(grupos, AMARILLOS)
    if lejanas:   # los núcleos de la primera zona (las demás tienen su propio tramo)
        graves_n = nucleos_afectados(principal, n=10)
        otras = ciudades_zoom(principal, AMARILLOS)
    # orden de prioridad (el primero nunca se queda sin sitio): los 4 mayores con aviso, las ciudades grandes con
    # amarillo (Madrid no puede faltar), el resto con aviso y, al final, las de referencia
    # primero las ciudades principales que se ven (capitales y de más de 50.000), luego los núcleos de la zona
    # del aviso de mayor a menor, y el resto: nunca un mapa con solo cuatro pueblos pequeños
    from .config import CIUDADES as _CIU
    _caps = {c["nombre"] for c in _CIU}
    grandes = [c for c in otras if c["poblacion"] >= 50000 or c["nombre"] in _caps]
    principales_dentro = [c for c in graves_n if c["poblacion"] >= 20000]
    nucleos = principales_dentro + grandes + [c for c in graves_n if c not in principales_dentro] + \
        [c for c in otras if c not in grandes]
    # si el guion nombra un pueblo o ciudad, se señala en el mapa (por delante de los que no se nombran)
    nombrados = nucleos_nombrados(" ".join(guion["segmentos"].values()), grupos)
    vistos = {c["nombre"] for c in nombrados}
    nucleos = nombrados + [c for c in nucleos if c["nombre"] not in vistos]
    consejos = [c.upper()[:28] for c in (guion.get("consejos_pantalla") or [])][:3] or \
        CONSEJOS_BASE.get(grupos[0]["fenomeno"], ["SIGUE A AEMET", "PRECAUCIÓN", "LLAMA AL 112"])
    gr = grupos[0]
    lluvia_capa = evol_capa = None
    if CAMPO_AVISO[0] and "lluvia" in guion["segmentos"]:
        from . import campos
        lluvia_capa = campos.capa_lluvia_fuerte(CAMPO_AVISO[0][0], "LLUVIA ACUMULADA PREVISTA (L/M²)")
        if "evolucion" in guion["segmentos"] and len(CAMPO_AVISO[0]) > 2:
            h_ = CAMPO_AVISO[0][2]
            evol_capa = campos.capa_evolucion(h_["lons"], h_["lats"], h_["horas"], h_["cubo"], h_["canaria"])
        if len(CAMPO_AVISO[0]) > 2 and CAMPO_AVISO[0][2].get("cajas"):   # el acumulado creciendo, zona a zona
            h_ = CAMPO_AVISO[0][2]
            lluvia_capa = campos.capa_acumulado(h_["lons"], h_["lats"], h_["horas"], h_["cubo"], h_["canaria"],
                                                h_["cajas"]) or lluvia_capa
    kwargs = {
        "vistas": {"intro": VISTA_GENERAL, "zonas": zona, "evolucion": zona, "lluvia": zona, "consejos": zona,
                   "cierre": zona},
        "sin_marcadores": ("intro", "zonas", "evolucion", "lluvia", "consejos", "cierre"),
        "transiciones": {"zonas": 2.4},   # zoom lento de toda España a la zona del aviso
        "pills": {"zonas": "ZONAS Y HORAS", "evolucion": "¿CUÁNDO LLOVERÁ MÁS?", "lluvia": "¿CUÁNTO VA A LLOVER?",
                  "consejos": "QUÉ HACER",
                  "cierre": "COMPÁRTELO",
                  "promesa": "COMPÁRTELO CON QUIEN VIVA ALLÍ", "cierre_1": "COMPÁRTELO",
                  "cierre_2": "con quien viva en esas zonas", "cierre_3": "Sígueme · avisos al momento"},
        "capas": {"intro": _capa_poligonos(grupos + NARANJAS_CONTEXTO + YA_AVISADO + AMARILLOS),
                  "zonas": _zonas_con_datos(grupos + NARANJAS_CONTEXTO + YA_AVISADO + AMARILLOS,
                                            grupos + NARANJAS_CONTEXTO, zona, nucleos),
                  **({"lluvia": _juntar_capas(lluvia_capa, _capa_nucleos(
                      nucleos, reservado=getattr(lluvia_capa, "reservado", None)))} if lluvia_capa else {}),
                  **({"evolucion": _juntar_capas(evol_capa, _capa_nucleos(nucleos))} if evol_capa else {}),
                  # en «qué hacer» manda la tarjeta de consejos: sin nombres de pueblos encima
                  "consejos": _capa_poligonos(grupos + NARANJAS_CONTEXTO + YA_AVISADO + AMARILLOS, consejos=consejos),
                  "cierre": _capa_poligonos(grupos + NARANJAS_CONTEXTO + YA_AVISADO + AMARILLOS)},
        "gancho": _gancho_aviso(grupos),
        "aviso_portada": {"nivel": gr["nivel"],
                          "fenomeno": " y ".join(dict.fromkeys("oleaje" if "costeros" in x["fenomeno"] else x["fenomeno"]
                                                               for x in grupos)) if gr["nivel"] == "naranja"
                          else ("oleaje" if "costeros" in gr["fenomeno"] else gr["fenomeno"]),
                          "icono": _gancho_aviso(grupos).get("icono"),
                          "ciudades": _ciudades_portada_todos(grupos),
                          "cuando": _cuando_portada(gr, hoy), "dato": dato_aviso(gr),
                          "fecha": _fecha_portada(gr, hoy),
                          "variante": len(list(HISTORIAL.glob("aviso-*.json")))},
        "portada_txt": ("AVISO DE AEMET", f"AVISO {gr['nivel'].upper()}", gr["fenomeno"].upper(),
                        tuple((z.upper()[:30], COLOR_NIVEL.get(gr["nivel"], (255, 205, 40)))
                              for z in (gr.get("ciudades") or [x.split(" - ")[-1] for x in gr["zonas"]])[:2])),
    }
    if lejanas:   # zoom out y zoom in a cada zona lejana cuando se habla de ella; los consejos, con toda España
        todos = grupos + NARANJAS_CONTEXTO + YA_AVISADO + AMARILLOS
        for n, r in enumerate(lejanas, 2):
            k = f"zonas{n}"
            if k not in guion["segmentos"]:
                continue
            nn = nucleos_afectados(r, n=10)
            nn = [c for c in nn if c["poblacion"] >= 20000] + ciudades_zoom(r, AMARILLOS, n_amarillo=4, n_ref=5) + \
                [c for c in nn if c["poblacion"] < 20000]
            nom = nucleos_nombrados(guion["segmentos"][k], r)
            nn = nom + [c for c in nn if c["nombre"] not in {x["nombre"] for x in nom}]
            kwargs["vistas"][k] = _zona_zoom(r)
            kwargs["sin_marcadores"] += (k,)
            kwargs["transiciones"][k] = 3.4
            kwargs["pills"][k] = f"AVISO {max(r, key=lambda x: NIVELES[x['nivel']])['nivel'].upper()}"
            kwargs["capas"][k] = _zonas_con_datos(todos, r, kwargs["vistas"][k], nn, lista=r)
        kwargs["vistas"]["consejos"] = kwargs["vistas"]["cierre"] = VISTA_GENERAL
        kwargs["transiciones"]["consejos"] = 2.4
    for k_ in ("evolucion", "lluvia"):   # mapas de colores: con el plano ya quieto (durante el zoom se veía un cuadrado)
        if k_ in kwargs["capas"]:
            kwargs["capas"][k_].solo_en_plano = True
    corte = _corte_contexto(guion["segmentos"].get("zonas", ""), grupos[0]["nivel"])
    if corte:   # al pasar a contar los avisos de menor nivel: zoom out a todo lo que tiene aviso (plano nuevo)
        contexto = (RACIMOS_AVISO[0][0] if lejanas else grupos + NARANJAS_CONTEXTO) + \
            [x for x in AMARILLOS if x.get("poligonos") and not all(la < 30 for pol in x["poligonos"] for _, la in pol)]
        try:
            amplia = _zona_zoom(contexto)
        except Exception:  # noqa: BLE001
            amplia = VISTA_GENERAL
        todos_ = grupos + NARANJAS_CONTEXTO + YA_AVISADO + AMARILLOS
        nn2 = nucleos_nombrados(guion["segmentos"]["zonas"], contexto)
        nn2 += [c for c in ciudades_zoom(contexto, AMARILLOS, n_amarillo=5, n_ref=6)
                if c["nombre"] not in {x["nombre"] for x in nn2}]
        pa_, pz_ = (amplia[1] - amplia[0]), (zona[1] - zona[0])
        if pa_ >= pz_ * 1.25:   # solo si de verdad se abre el plano (si no, sería un zoom que no cuenta nada)
            kwargs["partes"] = {"zonas": (corte, amplia, _zonas_con_datos(todos_, contexto, amplia, nn2))}
    if TEMPORAL_AVISO[0] and "temporal" in guion["segmentos"]:   # mapa amplio y vuelta a la zona, con zoom lento
        from .sistemas import VISTA_SISTEMA
        kwargs["vistas"]["temporal"] = VISTA_SISTEMA
        kwargs["sin_marcadores"] += ("temporal",)
        kwargs["canarias_real"] = ("temporal",)   # Canarias en su sitio, sin recuadro: se ve cómo le afecta
        kwargs["transiciones"]["temporal"] = 2.0
        kwargs["pills"]["temporal"] = TEMPORAL_AVISO[0][2]
        kwargs["capas"]["temporal"] = TEMPORAL_AVISO[0][0]
        orden_ = [k for k in guion["orden"] if k in guion["segmentos"]]
        if "temporal" in orden_ and orden_.index("temporal") + 1 < len(orden_):
            kwargs["transiciones"].setdefault(orden_[orden_.index("temporal") + 1], 2.0)
    if YA_AVISADO and "sigue" in guion["segmentos"]:   # lo ya contado: zoom out de la zona nueva y zoom in a esa
        todos = grupos + NARANJAS_CONTEXTO + YA_AVISADO + AMARILLOS
        nn = nucleos_afectados(YA_AVISADO, n=6)
        nn = [c for c in nn if c["poblacion"] >= 20000] + ciudades_zoom(YA_AVISADO, AMARILLOS, n_amarillo=3, n_ref=5) + \
            [c for c in nn if c["poblacion"] < 20000][:3]
        kwargs["vistas"]["sigue"] = _zona_zoom(YA_AVISADO)
        kwargs["sin_marcadores"] += ("sigue",)
        kwargs["transiciones"]["sigue"] = 3.4
        kwargs["pills"]["sigue"] = "SIGUE EN VIGOR"
        kwargs["capas"]["sigue"] = _juntar_capas(_capa_poligonos(todos, con_lista=True),
                                                _capa_nucleos(nn, reservado=_caja_lista(YA_AVISADO)))
        kwargs["vistas"]["consejos"] = kwargs["vistas"]["cierre"] = VISTA_GENERAL
        kwargs["transiciones"]["consejos"] = 2.4
    with duracion(*dur_aviso):
        video = _producir(f"aviso_{hoy.isoformat()}" + (f"_{sufijo}" if sufijo else ""), guion, plan, total, trozos, kwargs, [], None,
                          g.fecha_larga(hoy).upper(), salida, trabajo)
    caption = caption_aviso(grupos, guion.get("caption") if guion.get("origen") in ("claude", "mismo guion") else None)
    return {"tipo": "aviso", "fecha": hoy.isoformat(), "video": str(video), "caption": caption,
            "titular": guion.get("titular"), "motor_voz": motor, "origen_guion": guion.get("origen"),
            "duracion": round(voz.duracion(video), 2), "firma": firma(grupos), "guion": guion["segmentos"],
            "nivel_max": max(NIVELES[x["nivel"]] for x in grupos),
            "avisos": [cumplido.resumen_aviso(x) for x in grupos]}


def avisos_demo() -> list[dict]:
    pol = [(-0.6, 39.9), (-0.1, 39.9), (0.1, 39.4), (-0.2, 38.9), (-0.5, 38.9), (-0.7, 39.4)]
    pol2 = [(-0.5, 38.8), (0.2, 38.8), (0.2, 38.4), (-0.6, 38.3)]
    return [{"fenomeno": "lluvias", "nivel": "rojo", "zonas": ["Litoral sur de Valencia", "Litoral norte de Valencia"],
             "inicio": "2026-10-26T06:00:00+01:00", "fin": "2026-10-26T23:59:59+01:00",
             "descripcion": "Precipitación acumulada en una hora de 90 litros por metro cuadrado.",
             "instruccion": "Tome medidas preventivas y actúe según las indicaciones de las autoridades.",
             "poligonos": [pol]},
            {"fenomeno": "lluvias", "nivel": "naranja", "zonas": ["Litoral norte de Alicante"],
             "inicio": "2026-10-26T06:00:00+01:00", "fin": "2026-10-26T23:59:59+01:00",
             "descripcion": "Precipitación acumulada en una hora de 40 litros por metro cuadrado.",
             "instruccion": "Esté preparado.", "poligonos": [pol2]}]


# ================================================================ publicación y CLI
def _publicar(meta: dict, hoy: date):
    from . import uploadpost
    from .main import publicar_youtube
    from .tiktok import hay_credenciales, publicar_con_reintentos
    hecho = False
    if uploadpost.disponible():
        try:
            meta["primer_comentario"] = None if meta.get("tipo") == "aviso" else uploadpost.comentario_pueblo(hoy)
            meta["tiktok"] = uploadpost.publicar_tiktok(Path(meta["video"]), meta["caption"], "tiempo",
                                                        primer_comentario=meta["primer_comentario"])
            hecho = True
        except Exception as e:  # noqa: BLE001
            log.error("Upload-Post falló (%s): borrador", e)
    if not hecho and not hay_credenciales():
        meta["tiktok"] = publicar_con_reintentos(Path(meta["video"]), meta["caption"], 0)
    meta["tipo_youtube"] = {"semana": "semana", "resto": "semana", "finde": "finde"}.get(meta.get("tipo"), "aviso")
    publicar_youtube(meta, hoy)
    uploadpost.instagram_seguro(meta)   # también como Reel en Instagram


def _guardar_texto(meta: dict, titulo: str):
    """Añade el texto del especial a la página del móvil (docs/hoy.html) junto al del parte."""
    from .repo import subir
    ruta = RAIZ / "docs" / "hoy.json"
    try:
        datos = json.loads(ruta.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        datos = {}
    hoy = ahora().date().isoformat()
    if datos.get("fecha") != hoy:
        datos = {"fecha": hoy, "caption": datos.get("caption", ""), "anterior": True}
    datos.setdefault("extras", []).append({"titulo": titulo, "caption": meta["caption"], "hora": f"{ahora():%H:%M}"})
    ruta.write_text(json.dumps(datos, ensure_ascii=False, indent=1), encoding="utf-8")
    subir([ruta], f"Texto del especial: {titulo}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tipo", choices=["finde", "avisos", "semana", "resto"])
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--publicar", action="store_true")
    ap.add_argument("--esperar", action="store_true", help="finde: esperar a las 17:30")
    ap.add_argument("--fecha")
    ap.add_argument("--salida", default=str(RAIZ / "salida_especial"))
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    hoy = date.fromisoformat(a.fecha) if a.fecha else ahora().date()
    HISTORIAL.mkdir(exist_ok=True)

    if a.tipo == "finde":
        hist = HISTORIAL / f"finde-{hoy.isoformat()}.json"
        if hist.exists() and not a.demo:
            log.info("El vídeo del finde ya está hecho")
            return
        with duracion(*DURACION_FINDE):
            meta = fin_de_semana(hoy, Path(a.salida), a.demo)
        titulo = "Fin de semana"
    elif a.tipo in ("semana", "resto"):
        global MODO_SEMANA
        MODO_SEMANA = a.tipo
        hist = HISTORIAL / f"{a.tipo}-{hoy.isoformat()}.json"
        if hist.exists() and not a.demo and os.environ.get("REHACER"):
            # a mano («resto publicar rehacer»): se rehace con el mismo guion (guiones/<tipo>-<fecha>.json sigue ahí)
            log.info("Se rehace el vídeo de %s con el mismo guion", a.tipo)
            hist.rename(hist.with_name(hist.stem + "-anterior.json"))
        if hist.exists() and not a.demo:
            log.info("El vídeo de %s ya está hecho", a.tipo)
            return
        with duracion(*DURACION_SEMANA):  # el vídeo estrella: más largo (y hace de parte de mañana)
            meta = la_semana(hoy, Path(a.salida), a.demo)
        titulo = "La semana que viene" if a.tipo == "semana" else "Lo que queda de semana"
    else:
        if a.demo:
            grupos = avisos_demo()
        else:
            clave = os.environ.get("AEMET_API_KEY", "")
            todos = descargar_avisos(clave)
            grupos = agrupar(avisos_relevantes(todos, datetime.now().astimezone()))
            AMARILLOS[:] = amarillos_cerca(todos, grupos, datetime.now().astimezone())
        if not grupos:
            log.info("No hay avisos naranjas ni rojos en poblaciones de más de 100.000 habitantes")
            for x in ([] if a.demo else todos):
                if NIVELES.get(x["nivel"], 0) >= 2:
                    log.info("  (descartado) %s %s %s → %s %s", x["nivel"], x["fenomeno"], x.get("zona"), x.get("inicio"),
                             x.get("fin"))
            return
        # Un vídeo por nivel y día: uno con todos los rojos y otro con todos los naranjas
        for nivel in ("rojo", "naranja"):
            del_nivel = [x for x in grupos if x["nivel"] == nivel]
            if not del_nivel or os.environ.get("SOLO_NIVEL", nivel) != nivel:
                continue
            hist_n = HISTORIAL / f"aviso-{hoy.isoformat()}-{nivel}.json"
            AMPLIACION[:] = []
            YA_AVISADO[:] = []
            CAMBIOS_YA_AVISADO[:] = []
            if hist_n.exists() and not a.demo:
                # Ya salió el de hoy: solo se hace otro si AEMET ha AMPLIADO el aviso a sitios nuevos (Gran Canaria
                # el 8/11/2026). Nunca más de tres vídeos del mismo nivel en un día.
                previos = sorted(HISTORIAL.glob(f"aviso-{hoy.isoformat()}-{nivel}*.json"))
                ya = set()
                for f in previos:
                    for x in json.loads(f.read_text(encoding="utf-8")).get("avisos") or []:
                        ya |= set(x.get("ciudades") or []) | set(x.get("zonas") or [])
                nuevos = list(dict.fromkeys(c for x in del_nivel for c in sitios_aviso(x) + (x.get("ciudades") or [])
                                            if c not in ya and not any(c in z for z in ya)))
                if os.environ.get("REHACER"):   # a mano: rehacer el vídeo de hoy (zoom más cerca, etc.)
                    nuevos = ["(rehecho)"] if os.environ.get("MISMO_GUION") else (nuevos or ["(rehecho)"])
                # Un solo vídeo por episodio (20-nov-2026: el oleaje de Galicia y el Cantábrico salió en seis vídeos en
                # tres días y cada uno rindió menos que el anterior). Un ROJO en una zona nueva sale siempre; una
                # ampliación NARANJA solo si llega a una ciudad muy grande (Madrid, Barcelona…): si no, se cuenta en el
                # siguiente parte, que ya recibe todos los avisos en vigor.
                if nuevos and nivel != "rojo" and not os.environ.get("REHACER"):
                    from .poblaciones import MUY_GRANDES
                    grandes = [c for c in nuevos if c in MUY_GRANDES]
                    if not grandes:
                        log.info("AEMET amplía el aviso naranja a %s: sin vídeo propio (se cuenta en el parte)", nuevos)
                        nuevos = []
                if not nuevos or (nivel != "rojo" and len(previos) >= 3 and not os.environ.get("REHACER")):
                    log.info("El vídeo de avisos %ss de hoy ya está publicado (sin sitios nuevos). En vigor: %s", nivel,
                             "; ".join(", ".join(sitios_aviso(x)) for x in del_nivel))
                    continue
                AMPLIACION[:] = [x for x in nuevos if x != "(rehecho)"]
                if AMPLIACION:   # el vídeo, solo de las zonas nuevas; lo ya contado, por encima
                    del_nivel, YA_AVISADO[:] = _partir_ampliacion(del_nivel, ya)
                    try:
                        CAMBIOS_YA_AVISADO[:] = _comparar_ya_avisado(YA_AVISADO, [
                            x for f in previos for x in json.loads(f.read_text(encoding="utf-8")).get("avisos") or []])
                    except Exception as e:  # noqa: BLE001
                        log.warning("No se pudo comparar lo ya avisado: %s", e)
                        CAMBIOS_YA_AVISADO[:] = []
                    log.info("Ya contado, comprobado: %s", " | ".join(CAMBIOS_YA_AVISADO))
                log.info("AEMET amplía el aviso %s a: %s → vídeo nuevo", nivel, nuevos)
                hist_n = HISTORIAL / f"aviso-{hoy.isoformat()}-{nivel}-{len(previos) + 1}.json"
            if not a.demo and not AMPLIACION and not os.environ.get("REHACER") and _repetido(del_nivel, hoy, nivel):
                log.info("Aviso %s ya contado en los últimos 3 días (mismo fenómeno y zona): no se repite el vídeo", nivel)
                continue
            NARANJAS_CONTEXTO[:] = [x for x in grupos if nivel == "rojo" and x["nivel"] == "naranja"
                                    and x["fenomeno"] in {r["fenomeno"] for r in del_nivel}]
            if YA_AVISADO:   # en una ampliación, solo los naranjas de alrededor de lo nuevo
                NARANJAS_CONTEXTO[:] = [x for x in NARANJAS_CONTEXTO if any(_cerca(x, r) for r in del_nivel)]
            # Un aviso naranja o rojo SALE SÍ O SÍ: si algo falla, se reintenta cada vez con menos adornos
            meta = reserva = None
            for ajuste in ("completo", "sin mapa de lluvia", "guion de respaldo"):
                try:
                    if ajuste == "sin mapa de lluvia":
                        os.environ["SIN_CAMPO_AVISO"] = "1"
                    if ajuste == "guion de respaldo":
                        os.environ["PERMITIR_PLANTILLA"] = "1"
                    m_ = video_aviso(del_nivel, hoy, Path(a.salida), a.demo, sufijo=nivel)
                    # Control de calidad también en los avisos: si el vídeo sale mal (fallo grave), se rehace con el
                    # siguiente ajuste en vez de publicarlo así. Si ningún intento sale limpio, se publica el último
                    # que se pudo montar: un aviso naranja o rojo no se queda sin salir.
                    try:
                        from . import control
                        m_["control"] = control.revisar(Path(m_["video"]))
                        control.reiniciar()
                    except Exception as e:  # noqa: BLE001
                        log.warning("Control de calidad no disponible: %s", e)
                    reserva = m_
                    if (m_.get("control") or {}).get("graves") and ajuste != "guion de respaldo" and not a.demo:
                        log.error("El vídeo del aviso %s no pasa el control (%s): se rehace (%s)", nivel,
                                  "; ".join(m_["control"]["graves"]), ajuste)
                        continue
                    meta = m_
                    break
                except Exception as e:  # noqa: BLE001
                    log.error("Vídeo del aviso %s falló (%s): %s → se reintenta", nivel, ajuste, e)
            if meta is None and reserva is not None and Path(reserva["video"]).exists():
                meta = reserva
            if meta is None:
                (RAIZ / "aviso_fallo.txt").write_text(f"El vídeo del aviso {nivel} falló tres veces", encoding="utf-8")
                raise RuntimeError(f"El vídeo del aviso {nivel} falló tres veces")
            _cerrar(meta, f"Aviso {nivel}", hist_n, a, hoy)
        return

    _cerrar(meta, titulo, hist, a, hoy)


def _repetido(grupos, hoy: date, nivel: str) -> bool:
    """True si ayer ya se publicó un vídeo del mismo nivel, fenómeno y zona (el 4/11/2026 el segundo aviso seguido
    de Cartagena se quedó en 283 visualizaciones: la gente ya lo había visto). Un rojo nuevo sí sale siempre."""
    # 20-nov-2026: se mira el episodio entero (los tres días anteriores y todos los vídeos de cada día), no solo el
    # primer vídeo de ayer: el oleaje del Cantábrico volvió a salir el jueves de madrugada tras tres vídeos el martes.
    if nivel == "rojo":
        return False
    ayer = []
    for k in (1, 2, 3):
        for ruta in HISTORIAL.glob(f"aviso-{(hoy - timedelta(days=k)).isoformat()}-{nivel}*.json"):
            if "anterior" in ruta.name:
                continue
            try:
                ayer += json.loads(ruta.read_text(encoding="utf-8")).get("avisos") or []
            except Exception:  # noqa: BLE001
                pass
    if not ayer:
        return False
    vistos = {(x["fenomeno"], c) for x in ayer for c in (x.get("ciudades") or []) + (x.get("zonas") or [])}
    return all((gr.get("ciudades") or gr.get("zonas")) and
               all((gr["fenomeno"], c) in vistos for c in (gr.get("ciudades") or gr.get("zonas")))
               for gr in grupos)


def _cerrar(meta: dict, titulo: str, hist: Path, a, hoy: date):
    log.info("Especial listo: %s (%.2f s, voz %s, guion %s)", meta["video"], meta["duracion"], meta["motor_voz"],
             meta["origen_guion"])
    (Path(a.salida) / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    if a.demo:
        return
    _guardar_texto(meta, titulo)
    # Control de calidad antes de publicar. Los avisos naranjas y rojos salen SIEMPRE (solo se anota); el resto de
    # especiales no se publica si hay un fallo grave (queda como artefacto y se avisa).
    try:
        from . import control
        res_ = meta.get("control") or control.revisar(Path(meta["video"]))
        meta["control"] = res_
        if control.bloquea(res_) and a.tipo != "avisos":
            log.error("NO se publica: %s", "; ".join(res_["graves"]))
            meta["no_publicado"] = "; ".join(res_["graves"])
            a.publicar = False
        control.reiniciar()
    except Exception as e:  # noqa: BLE001
        log.warning("Control de calidad no disponible: %s", e)
    if a.publicar:
        if a.esperar and a.tipo in ("finde", "semana", "resto"):
            from .horario import TZ
            import time as _t
            h, m = 20, 26   # viernes, domingo y miércoles no hay parte: el especial lo sustituye
            objetivo = ahora().replace(hour=h, minute=m, second=0, microsecond=0)
            falta = (objetivo - ahora()).total_seconds()
            if 0 < falta < 4 * 3600:
                log.info("Esperando %.0f min hasta la hora de publicación", falta / 60)
                _t.sleep(falta)
        _publicar(meta, hoy)
        if VOZ_USADA:
            from .config import registrar_voz
            registrar_voz(VOZ_USADA, hoy)
    meta.setdefault("voz", VOZ_USADA)
    hist.write_text(json.dumps({k: v for k, v in meta.items() if k != "video"}, ensure_ascii=False, indent=1),
                    encoding="utf-8")


if __name__ == "__main__":
    main()
