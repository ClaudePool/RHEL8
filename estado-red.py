#!/usr/libexec/platform-python
# -*- coding: utf-8 -*-
"""Estado de la red: esquema de equipos con un led por IP según responda al ping.

Un solo archivo, sin nada que instalar. Solo usa lo que trae RHEL 8 con
escritorio: el Python del sistema (3.6), GTK 3 y la orden ping.

  Abrir:            /usr/libexec/platform-python estado-red.py
  Quitar del menú:  /usr/libexec/platform-python estado-red.py --quitar-menu

La primera vez que se abre crea "estado-red.conf" (los equipos y las IPs) y
añade la aplicación al menú del usuario.
"""
import configparser
import html
import ipaddress
import ctypes as C
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor

APP_ID = "local.EstadoRed"
NOMBRE = "Estado de la red"
RUTA = os.path.realpath(__file__)

CONF_EJEMPLO = """\
# ESTADO DE LA RED: configuración
# Al guardar este archivo, la ventana se actualiza sola.
# Las líneas que empiezan por # son comentarios.

[general]
titulo = Estado de la red
# Segundos entre un ping y el siguiente
intervalo = 5
# Segundos que se espera cada respuesta
espera = 2
# Pings fallidos seguidos para poner el led en rojo
fallos = 2
# Equipo desde el que se mira la red: lo que quede detrás de un equipo caído
# se muestra como rama sin conexión. Si no se indica, es este servidor (si
# está en la lista) o, si no, el primer equipo.
origen = Router

# EQUIPOS: un bloque por equipo, con su nombre entre corchetes.
#   ip       una dirección, o varias separadas por comas (un led para cada una)
#   tipo     internet, router, firewall, switch, wifi, servidor, almacenamiento,
#            puesto, portatil, impresora, camara, telefono, otro
#   fila     1 es la de arriba
#   columna  1 es la de la izquierda; admite medios (2.5) para centrar
#   conecta  equipos con los que se une, separados por comas (basta con
#            indicarlo en uno de los dos extremos)
#   mensaje  qué hacer si no responde; aparece en la parte inferior. Puede
#            ocupar varias líneas si las siguientes empiezan con espacios

[Router]
ip = 192.168.1.1
tipo = router
fila = 1
columna = 1.5
conecta = Firewall
mensaje = Comprueba que el router está encendido y el cable WAN conectado.
    Si sigue igual, apágalo 30 segundos y vuelve a encenderlo.

[Firewall]
ip = 192.168.1.2, 10.0.0.1
tipo = firewall
fila = 1
columna = 2.5
conecta = Switch
mensaje = Revisa los leds de los puertos 1 y 2 del firewall.

[Switch]
ip = 192.168.1.3
tipo = switch
fila = 1
columna = 3.5
conecta = Servidor 1, Servidor 2, Puesto 1, Impresora
mensaje = Comprueba la alimentación del switch en el armario.
    Revisa que el cable del puerto 1 al firewall tiene luz.

[Servidor 1]
ip = 192.168.1.10
tipo = servidor
fila = 2
columna = 1
mensaje = Mira en la consola si el servidor ha arrancado.

[Servidor 2]
ip = 192.168.1.11
tipo = servidor
fila = 2
columna = 2
mensaje = Mira en la consola si el servidor ha arrancado.

[Puesto 1]
ip = 192.168.1.50
tipo = puesto
fila = 2
columna = 3
mensaje = Comprueba que el equipo está encendido y con el cable de red conectado.

[Impresora]
ip = 192.168.1.60
tipo = impresora
fila = 2
columna = 4
mensaje = Comprueba que está encendida y sin atascos de papel.
    Imprime la hoja de red y confirma que la IP es 192.168.1.60.
"""

ICONO_SVG = """\
<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 128 128">
<rect x="6" y="6" width="116" height="116" rx="24" fill="#23262c"/>
<path d="M64 48V66M34 84V66H94V84" fill="none" stroke="#aeb4bd" stroke-width="5"/>
<rect x="44" y="24" width="40" height="26" rx="5" fill="#e6e8eb"/>
<rect x="16" y="82" width="36" height="24" rx="5" fill="#e6e8eb"/>
<rect x="76" y="82" width="36" height="24" rx="5" fill="#e6e8eb"/>
<circle cx="64" cy="37" r="7" fill="#2da44e"/><circle cx="34" cy="94" r="7" fill="#2da44e"/>
<circle cx="94" cy="94" r="7" fill="#e5534b"/></svg>
"""

# Colores -------------------------------------------------------------------
FONDO, TARJETA, BORDE = "#17191d", "#23262c", "#3a3f47"
TEXTO, SUAVE = "#e6e8eb", "#aeb4bd"
TARJETA_ROJA = "#4a1f22"
VERDE, ROJO, GRIS, AMBAR = "#3fb950", "#e5534b", "#6b7380", "#e3b341"
ROJO_TEXTO = "#ff8a80"

CSS = """
window, headerbar { background: #17191d; color: #e6e8eb; }
headerbar { background: #23262c; border-bottom: 1px solid #3a3f47; box-shadow: none; }
headerbar .title { color: #e6e8eb; }
headerbar button { background: #2f343c; color: #e6e8eb; border: 1px solid #4b525d;
  box-shadow: none; text-shadow: none; }
headerbar button:hover { background: #3a3f47; }
scrolledwindow { border-top: 1px solid #3a3f47; }
textview, textview text { background: #1d2025; color: #e6e8eb; font-size: 10pt; }
textview text selection { background: #3d5a80; color: #ffffff; }
"""


# Configuración --------------------------------------------------------------
class ErrorConf(Exception):
    pass


class Equipo(object):
    def __init__(self, nombre, ips, tipo, fila, columna, conecta, mensaje=""):
        self.mensaje = mensaje
        self.nombre, self.ips, self.tipo = nombre, ips, tipo
        self.fila, self.columna, self.conecta = fila, columna, conecta


class Conf(object):
    def __init__(self):
        self.titulo, self.intervalo, self.espera, self.fallos = NOMBRE, 5, 2, 2
        self.equipos, self.enlaces = [], []
        self.origen, self.vecinos = None, {}


def lista(texto):
    return [p.strip() for p in texto.replace("\n", ",").split(",") if p.strip()]


def ruta_conf():
    """Junto al script; si ahí no se puede escribir, en ~/.config."""
    junto = os.path.join(os.path.dirname(RUTA), "estado-red.conf")
    if os.path.exists(junto) or os.access(os.path.dirname(RUTA), os.W_OK):
        return junto
    return os.path.expanduser("~/.config/estado-red/estado-red.conf")


def leer_conf(ruta):
    ini = configparser.ConfigParser(interpolation=None, default_section="\0")
    try:
        with open(ruta, encoding="utf-8-sig") as f:
            ini.read_file(f)
    except OSError as e:
        raise ErrorConf("no se puede leer el archivo ({})".format(e.strerror))
    except UnicodeDecodeError:
        raise ErrorConf("el archivo debe guardarse como UTF-8")
    except configparser.DuplicateSectionError as e:
        raise ErrorConf("línea {}: el equipo «{}» está repetido".format(e.lineno, e.section))
    except configparser.DuplicateOptionError as e:
        raise ErrorConf("línea {}: «{}» está repetido en «{}»".format(e.lineno, e.option, e.section))
    except configparser.MissingSectionHeaderError as e:
        raise ErrorConf("línea {}: falta el nombre del equipo entre corchetes".format(e.lineno))
    except configparser.ParsingError as e:
        raise ErrorConf("línea {}: no se entiende, falta «=»".format(e.errors[0][0]))

    def numero(sec, clave, defecto, minimo, maximo, entero=True):
        texto = ini.get(sec, clave, fallback=str(defecto)).strip()
        try:
            n = float(texto.replace(",", "."))
            if not minimo <= n <= maximo or (entero and n != int(n)):
                raise ValueError
        except ValueError:
            raise ErrorConf("«{}» de «{}» debe ser un número{} entre {} y {}".format(
                clave, sec, " entero" if entero else "", minimo, maximo))
        return int(n) if entero else n

    c = Conf()
    if ini.has_section("general"):
        c.titulo = ini.get("general", "titulo", fallback=NOMBRE).strip() or NOMBRE
        c.intervalo = numero("general", "intervalo", 5, 2, 3600)
        c.espera = numero("general", "espera", 2, 1, 10)
        c.fallos = numero("general", "fallos", 2, 1, 20)

    for sec in ini.sections():
        if sec == "general":
            continue
        ips = lista(ini.get(sec, "ip", fallback=""))
        if not ips:
            raise ErrorConf("a «{}» le falta la ip".format(sec))
        for ip in ips:
            if not re.match(r"^[A-Za-z0-9:][A-Za-z0-9.:_%-]*$", ip):
                raise ErrorConf("«{}» no es una dirección válida (en «{}»)".format(ip, sec))
            if re.match(r"^[\d.]+$", ip):
                partes = ip.split(".")
                if len(partes) != 4 or any(not p or int(p) > 255 for p in partes):
                    raise ErrorConf("«{}» no es una IP válida (en «{}»)".format(ip, sec))
        tipo = unicodedata.normalize("NFD", ini.get(sec, "tipo", fallback="otro").strip().lower())
        tipo = "".join(ch for ch in tipo if not unicodedata.combining(ch))
        c.equipos.append(Equipo(sec, ips, tipo, numero(sec, "fila", 1, 1, 50),
                                numero(sec, "columna", 1, 1, 50, entero=False),
                                lista(ini.get(sec, "conecta", fallback="")),
                                ini.get(sec, "mensaje", fallback="").strip()))
    if not c.equipos:
        raise ErrorConf("no hay ningún equipo")

    por_nombre = {e.nombre.lower(): e for e in c.equipos}
    vistos = set()
    for i, e in enumerate(c.equipos):
        for o in c.equipos[:i]:
            if o.fila == e.fila and abs(o.columna - e.columna) < 1:
                raise ErrorConf("«{}» y «{}» se solapan: cambia la fila o la columna".format(
                    o.nombre, e.nombre))
        for n in e.conecta:
            o = por_nombre.get(n.lower())
            if o is None:
                raise ErrorConf("«{}» conecta con «{}», que no existe".format(e.nombre, n))
            par = frozenset((e.nombre, o.nombre))
            if o is not e and par not in vistos:
                vistos.add(par)
                c.enlaces.append((e, o))
    c.vecinos = {e: [] for e in c.equipos}
    for a, b in c.enlaces:
        c.vecinos[a].append(b)
        c.vecinos[b].append(a)
    origen = ini.get("general", "origen", fallback="").strip()
    if origen and origen.lower() not in por_nombre:
        raise ErrorConf("el origen «{}» no es ningún equipo".format(origen))
    c.origen = por_nombre.get(origen.lower()) or next(
        (e for e in c.equipos if any(es_local(ip) for ip in e.ips)), c.equipos[0])
    return c


def es_local(ip):
    """¿Es una dirección de este mismo servidor? Solo se puede reservar si lo es."""
    try:
        familia = socket.AF_INET6 if ipaddress.ip_address(ip).version == 6 else socket.AF_INET
        with socket.socket(familia, socket.SOCK_DGRAM) as s:
            s.bind((ip, 0))
        return True
    except (ValueError, OSError):
        return False


# Pings ----------------------------------------------------------------------
class Estado(object):
    """led: None (gris, sin comprobar), True (verde) o False (rojo)."""
    def __init__(self):
        self.led, self.ms, self.fallos, self.desde = None, None, 0, None


class Monitor(object):
    def __init__(self):
        self.cerrojo = threading.Lock()
        self.ya = threading.Event()
        self.conf, self.estados = Conf(), {}
        self.ultimo = None       # momento del último ping terminado
        self.inicio = time.monotonic()
        self.error = None
        self.ping = shutil.which("ping") or "/usr/bin/ping"
        self.pool = ThreadPoolExecutor(max_workers=64)

    def arrancar(self):
        hilo = threading.Thread(target=self._bucle)
        hilo.daemon = True
        hilo.start()

    def configurar(self, conf):
        with self.cerrojo:
            viejos = self.estados
            self.estados = {ip: viejos.get(ip) or Estado() for e in conf.equipos for ip in e.ips}
            self.conf = conf
        self.ya.set()

    def parado(self):
        """Segundos sin hacer ping y si ya son demasiados para fiarse de los leds."""
        pasado = time.monotonic() - (self.ultimo if self.ultimo is not None else self.inicio)
        return pasado, pasado > 3 * self.conf.intervalo + self.conf.espera + 3

    def _bucle(self):
        while True:
            self.ya.clear()
            inicio = time.monotonic()
            with self.cerrojo:
                conf, ips = self.conf, list(self.estados)
            try:
                for tarea in [self.pool.submit(self._ping, ip, conf) for ip in ips]:
                    tarea.result()
            except Exception as e:  # el hilo no debe morir nunca
                self.error = "Error al comprobar la red: {}".format(e)
            self.ya.wait(max(0.5, conf.intervalo - (time.monotonic() - inicio)))

    def _ping(self, ip, conf):
        cuando = time.time()
        try:
            p = subprocess.Popen([self.ping, "-n", "-c", "1", "-W", str(conf.espera), ip],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, universal_newlines=True,
                                 env=dict(os.environ, LC_ALL="C"))
        except OSError as e:
            self.error = "No se puede ejecutar ping: {}".format(e.strerror)
            return
        try:
            salida, err = p.communicate(timeout=conf.espera + 3)
        except subprocess.TimeoutExpired:
            p.kill()
            salida, err = p.communicate()
        if "not permitted" in err or "ermission denied" in err:
            self.error = "El sistema no permite usar ping a este usuario"
            return
        self.error = None
        m = re.search(r"time[=<]([\d.]+) ?ms", salida)
        with self.cerrojo:
            self.ultimo = time.monotonic()
            e = self.estados.get(ip)
            if e is None:
                return
            if p.returncode == 0:
                e.led, e.fallos, e.desde = True, 0, None
                e.ms = float(m.group(1)) if m else None
            else:
                e.fallos += 1
                if e.fallos == 1:
                    e.desde = cuando
                if e.fallos >= conf.fallos:
                    e.led = False


class Situacion(object):
    """led: True si responde alguna IP, False si no responde ninguna, None si no se sabe.
    cortado: queda detrás de un equipo caído. causa: el equipo que lo deja sin conexión."""
    def __init__(self, led):
        self.led, self.cortado, self.causa = led, False, None


def analizar(conf, estados):
    sit = {}
    for e in conf.equipos:
        leds = [estados[ip].led for ip in e.ips]
        sit[e] = Situacion(True if True in leds else None if None in leds else False)

    def recorrer(inicio, seguir):
        """Recorrido desde varios equipos. Devuelve de cuál de ellos viene cada uno."""
        de, cola = {e: e for e in inicio}, list(inicio)
        for e in cola:
            for v in conf.vecinos[e] if seguir(e) else ():
                if v not in de:
                    de[v] = de[e]
                    cola.append(v)
        return de

    # Un grupo de equipos sin unir al origen se mira desde el primero que tenga
    raices, vistos = [], set()
    for e in [conf.origen] + conf.equipos:
        if e not in vistos:
            grupo = recorrer([e], lambda _: True)
            vistos.update(grupo)
            raices.append(e)
            if all(sit[x].led is False for x in grupo):
                sit[e].causa = e
    alcanzados = recorrer(raices, lambda e: sit[e].led is not False)
    # Es avería propia, y no consecuencia de otra, si algún vecino sí funciona
    for e in conf.equipos:
        if sit[e].led is False and any(sit[v].led is not False for v in conf.vecinos[e]):
            sit[e].causa = e
        sit[e].cortado = e not in alcanzados
    averias = [e for e in conf.equipos if sit[e].causa is e]
    for e, causa in recorrer(averias, lambda _: True).items():
        if sit[e].causa is None and (sit[e].cortado or sit[e].led is False):
            sit[e].causa = causa
    return sit


def redactar(conf, estados, sit):
    """Texto (con formato Pango) del campo de mensajes."""
    esc = lambda t: html.escape(t, quote=False)
    partes = []
    for e in conf.equipos:
        mal = [ip for ip in e.ips if estados[ip].led is False]
        if not mal or sit[e].causa not in (None, e):
            continue
        desde = min(estados[ip].desde for ip in mal)
        t = '<span foreground="{}" weight="bold">{}</span>  <span foreground="{}">{} · sin respuesta desde {}</span>\n'
        t = t.format(ROJO_TEXTO, esc(e.nombre), SUAVE, esc(", ".join(mal)), hora(desde))
        t += esc(e.mensaje) if e.mensaje else '<span foreground="{}">{}</span>'.format(
            SUAVE, "Sin mensaje. Puedes añadirlo en Configurar, con «mensaje = …».")
        rama = [o.nombre for o in conf.equipos if o is not e and sit[o].causa is e]
        if rama:
            t += '\n<span foreground="{}">Rama sin conexión: {}</span>'.format(SUAVE, esc(", ".join(rama)))
        partes.append(t)
    if partes:
        return "\n\n".join(partes)
    leds = [s.led for s in estados.values()]
    return '<span foreground="{}">{}</span>'.format(
        SUAVE, "Comprobando los equipos…" if None in leds else "Sin incidencias: todos los equipos responden.")


# GTK 3 y cairo, directamente con ctypes ---------------------------------------
P, S, I, D, B = C.c_void_p, C.c_char_p, C.c_int, C.c_double, C.c_int
FN_DIBUJAR = C.CFUNCTYPE(B, P, P, P)
FN_SENAL = C.CFUNCTYPE(None, P, P)
FN_RELOJ = C.CFUNCTYPE(B, P)


class Extension(C.Structure):
    _fields_ = [(n, D) for n in ("xb", "yb", "ancho", "alto", "xa", "ya")]


def cargar():
    firmas = {
        "libgobject-2.0.so.0": {
            "g_signal_connect_data": (C.c_ulong, P, S, P, P, P, I),
        },
        "libglib-2.0.so.0": {
            "g_timeout_add": (C.c_uint, C.c_uint, FN_RELOJ, P),
            "g_set_prgname": (None, S), "g_set_application_name": (None, S),
        },
        "libgio-2.0.so.0": {"g_application_run": (I, P, I, P)},
        "libgdk-3.so.0": {"gdk_screen_get_default": (P,)},
        "libgtk-3.so.0": {
            "gtk_application_new": (P, S, I),
            "gtk_application_window_new": (P, P),
            "gtk_window_set_title": (None, P, S),
            "gtk_window_set_default_size": (None, P, I, I),
            "gtk_window_set_titlebar": (None, P, P),
            "gtk_window_set_default_icon_from_file": (B, S, P),
            "gtk_window_present": (None, P),
            "gtk_header_bar_new": (P,),
            "gtk_header_bar_set_title": (None, P, S),
            "gtk_header_bar_set_show_close_button": (None, P, B),
            "gtk_header_bar_pack_end": (None, P, P),
            "gtk_button_new_with_label": (P, S),
            "gtk_drawing_area_new": (P,),
            "gtk_box_new": (P, I, I), "gtk_box_pack_start": (None, P, P, B, B, C.c_uint),
            "gtk_scrolled_window_new": (P, P, P),
            "gtk_scrolled_window_set_policy": (None, P, I, I),
            "gtk_text_view_new": (P,), "gtk_text_view_get_buffer": (P, P),
            "gtk_text_view_set_editable": (None, P, B),
            "gtk_text_view_set_cursor_visible": (None, P, B),
            "gtk_text_view_set_wrap_mode": (None, P, I),
            "gtk_text_view_set_left_margin": (None, P, I),
            "gtk_text_view_set_right_margin": (None, P, I),
            "gtk_text_view_set_top_margin": (None, P, I),
            "gtk_text_view_set_bottom_margin": (None, P, I),
            "gtk_text_buffer_set_text": (None, P, S, I),
            "gtk_text_buffer_get_start_iter": (None, P, P),
            "gtk_text_buffer_insert_markup": (None, P, P, S, I),
            "gtk_container_add": (None, P, P),
            "gtk_widget_set_size_request": (None, P, I, I),
            "gtk_widget_set_tooltip_text": (None, P, S),
            "gtk_widget_show_all": (None, P),
            "gtk_widget_queue_draw": (None, P),
            "gtk_widget_get_allocated_width": (I, P),
            "gtk_widget_get_allocated_height": (I, P),
            "gtk_css_provider_new": (P,),
            "gtk_css_provider_load_from_data": (B, P, S, C.c_ssize_t, P),
            "gtk_style_context_add_provider_for_screen": (None, P, P, C.c_uint),
        },
        "libcairo.so.2": {
            "cairo_set_source_rgb": (None, P, D, D, D),
            "cairo_set_line_width": (None, P, D),
            "cairo_set_dash": (None, P, C.POINTER(D), I, D),
            "cairo_paint": (None, P), "cairo_fill": (None, P), "cairo_stroke": (None, P),
            "cairo_fill_preserve": (None, P),
            "cairo_new_path": (None, P), "cairo_close_path": (None, P),
            "cairo_move_to": (None, P, D, D), "cairo_line_to": (None, P, D, D),
            "cairo_rectangle": (None, P, D, D, D, D),
            "cairo_arc": (None, P, D, D, D, D, D),
            "cairo_save": (None, P), "cairo_restore": (None, P),
            "cairo_translate": (None, P, D, D), "cairo_scale": (None, P, D, D),
            "cairo_select_font_face": (None, P, S, I, I),
            "cairo_set_font_size": (None, P, D),
            "cairo_show_text": (None, P, S),
            "cairo_text_extents": (None, P, S, C.POINTER(Extension)),
        },
    }
    api = type("Api", (), {})()
    for biblioteca, funciones in firmas.items():
        dll = C.CDLL(biblioteca)
        for nombre, firma in funciones.items():
            f = getattr(dll, nombre)
            f.restype, f.argtypes = firma[0], list(firma[1:])
            setattr(api, nombre, f)
    return api


class Pincel(object):
    """Lo justo de cairo para dibujar la ventana."""
    def __init__(self, g, cr):
        self.g, self.cr = g, cr

    def color(self, h):
        self.g.cairo_set_source_rgb(self.cr, *[int(h[i:i + 2], 16) / 255.0 for i in (1, 3, 5)])

    def discontinua(self, si):
        self.g.cairo_set_dash(self.cr, (D * 2)(7, 5), 2 if si else 0, 0)

    def lineas(self, trazos, color, grosor=1.6, cerrar=False):
        """De una sola pasada: los tramos comunes no salen más gruesos."""
        g, cr = self.g, self.cr
        self.color(color)
        g.cairo_set_line_width(cr, grosor)
        g.cairo_new_path(cr)
        for puntos in trazos:
            g.cairo_move_to(cr, *puntos[0])
            for p in puntos[1:]:
                g.cairo_line_to(cr, *p)
            if cerrar:
                g.cairo_close_path(cr)
        g.cairo_stroke(cr)

    def linea(self, puntos, color, grosor=1.6, cerrar=False):
        self.lineas([puntos], color, grosor, cerrar)

    def caja(self, x, y, w, h, r, relleno, borde, grosor=1.0):
        g, cr = self.g, self.cr
        g.cairo_new_path(cr)
        for cx, cy, a in ((x + w - r, y + r, -1), (x + w - r, y + h - r, 0),
                          (x + r, y + h - r, 1), (x + r, y + r, 2)):
            g.cairo_arc(cr, cx, cy, r, a * 1.5708, (a + 1) * 1.5708)
        g.cairo_close_path(cr)
        if relleno:
            self.color(relleno)
            g.cairo_fill_preserve(cr)
        self.color(borde)
        g.cairo_set_line_width(cr, grosor)
        g.cairo_stroke(cr)

    def arco(self, x, y, r, color, a=0.0, b=6.2832, relleno=False, grosor=1.6):
        g, cr = self.g, self.cr
        self.color(color)
        g.cairo_new_path(cr)
        g.cairo_arc(cr, x, y, r, a, b)
        if relleno:
            g.cairo_fill(cr)
        else:
            g.cairo_set_line_width(cr, grosor)
            g.cairo_stroke(cr)

    def fuente(self, tam, negrita=False, mono=False):
        self.g.cairo_select_font_face(self.cr, b"monospace" if mono else b"sans", 0, int(negrita))
        self.g.cairo_set_font_size(self.cr, tam)

    def ancho(self, texto):
        e = Extension()
        self.g.cairo_text_extents(self.cr, texto.encode("utf-8"), C.byref(e))
        return e.xa

    def texto(self, x, y, texto, color, maximo=None, derecha=False):
        if maximo is not None and self.ancho(texto) > maximo:
            while texto and self.ancho(texto + "…") > maximo:
                texto = texto[:-1]
            texto = texto.rstrip() + "…"
        if derecha:
            x -= self.ancho(texto)
        self.color(color)
        self.g.cairo_new_path(self.cr)
        self.g.cairo_move_to(self.cr, x, y)
        self.g.cairo_show_text(self.cr, texto.encode("utf-8"))

    def partir(self, texto, maximo):
        lineas = [""]
        for palabra in texto.split():
            prueba = (lineas[-1] + " " + palabra).strip()
            if lineas[-1] and self.ancho(prueba) > maximo:
                lineas.append(palabra)
            else:
                lineas[-1] = prueba
        return lineas


# Iconos en una cuadrícula de 24x24: L línea, P polígono, R rectángulo,
# O círculo, A arco (grados), F punto relleno.
ICONOS = {
    "internet": ["O 12 12 9", "L 3 12 21 12", "L 12 3 8 8 8 16 12 21", "L 12 3 16 8 16 16 12 21"],
    "router": ["R 3 13 18 7", "F 7 16.5 1.2", "F 11 16.5 1.2", "L 17 13 17 5", "A 17 5 3 200 340"],
    "firewall": ["R 3 4 18 16", "L 3 9.3 21 9.3", "L 3 14.6 21 14.6", "L 9 4 9 9.3", "L 15 4 15 9.3",
                 "L 12 9.3 12 14.6", "L 9 14.6 9 20", "L 15 14.6 15 20"],
    "switch": ["R 2 8 20 9", "R 5 11 2 3", "R 9 11 2 3", "R 13 11 2 3", "R 17 11 2 3"],
    "wifi": ["A 12 19 14 225 315", "A 12 19 9.5 225 315", "A 12 19 5 225 315", "F 12 18.5 1.6"],
    "servidor": ["R 4 3 16 5.4", "R 4 9.4 16 5.4", "R 4 15.8 16 5.4", "F 7.5 5.7 1.1", "F 7.5 12.1 1.1",
                 "F 7.5 18.5 1.1"],
    "almacenamiento": ["R 5 3 14 18", "O 12 10 4", "F 12 10 1.2", "L 8 17.5 16 17.5"],
    "puesto": ["R 3 4 18 12", "L 12 16 12 20", "L 8 20 16 20"],
    "portatil": ["R 5 5 14 10", "P 5 15 19 15 22 19 2 19"],
    "impresora": ["R 3 9 18 8", "L 7 9 7 3 17 3 17 9", "R 7 14 10 7"],
    "camara": ["R 3 6 13 9", "P 16 9 21 6.5 21 14.5 16 12", "L 9 15 9 20", "L 5 20 13 20"],
    "telefono": ["R 7 2.5 10 19", "L 10.5 18.5 13.5 18.5"],
    "otro": ["R 4 6 16 12", "F 8 12 1.2", "F 12 12 1.2", "F 16 12 1.2"],
}


def dibujar_icono(p, tipo, x, y, escala, color):
    p.g.cairo_save(p.cr)
    p.g.cairo_translate(p.cr, x, y)
    p.g.cairo_scale(p.cr, escala, escala)
    for orden in ICONOS.get(tipo, ICONOS["otro"]):
        n = [float(v) for v in orden.split()[1:]]
        if orden[0] in "LP":
            p.linea(list(zip(n[::2], n[1::2])), color, 1.5, orden[0] == "P")
        elif orden[0] == "R":
            p.caja(n[0], n[1], n[2], n[3], 0.8, None, color, 1.5)
        elif orden[0] == "A":
            p.arco(n[0], n[1], n[2], color, n[3] * 0.0174533, n[4] * 0.0174533, grosor=1.5)
        else:
            p.arco(n[0], n[1], n[2], color, relleno=orden[0] == "F", grosor=1.5)
    p.g.cairo_restore(p.cr)


# Disposición del esquema ------------------------------------------------------
ANCHO, HUECO_X, HUECO_Y, MARGEN = 206, 34, 60, 28
CABECERA, ALTO_IP = 42, 36
CARRILES = (0, 10, -10, 20, -20)


class Plano(object):
    """Posición de cada equipo y recorrido de cada enlace sin cruzar tarjetas."""
    def __init__(self, conf):
        eq = conf.equipos
        c0 = min(e.columna for e in eq)
        f0, f1 = min(e.fila for e in eq), max(e.fila for e in eq)
        self.arriba, self.abajo, y = {}, {}, MARGEN
        for f in range(f0, f1 + 1):
            alto = max([CABECERA + ALTO_IP * len(e.ips) + 4 for e in eq if e.fila == f] or [0])
            self.arriba[f], self.abajo[f] = y, y + alto
            y += alto + (HUECO_Y if alto else 0)
        self.x = {e: MARGEN + (e.columna - c0) * (ANCHO + HUECO_X) + ANCHO / 2.0 for e in eq}
        self.equipos, self.usados = eq, {}
        self.rutas = [self._ruta(a, b) for a, b in conf.enlaces]
        xs = [x for r in self.rutas for x, _ in r]
        izq = min([0] + [x - MARGEN for x in xs])
        der = max([max(self.x.values()) + ANCHO / 2.0 + MARGEN] + [x + MARGEN for x in xs])
        self.x0, self.ancho = izq, der - izq
        self.alto = max([y - HUECO_Y] + [q[1] for r in self.rutas for q in r]) + MARGEN

    def _carril(self, fila, equipo):
        usados = self.usados.setdefault(fila, [])
        if equipo not in usados:
            usados.append(equipo)
        return CARRILES[usados.index(equipo) % len(CARRILES)]

    def _libre(self, x, f1, f2):
        return all(abs(self.x[e] - x) > ANCHO / 2.0 + 24
                   for e in self.equipos if f1 < e.fila < f2)

    def _ruta(self, a, b):
        if (b.fila, b.columna) < (a.fila, a.columna):
            a, b = b, a
        xa, xb = self.x[a], self.x[b]
        if a.fila == b.fila and not any(xa < self.x[e] < xb for e in self.equipos if e.fila == a.fila):
            y = (self.arriba[a.fila] + self.abajo[a.fila]) / 2.0
            return [(xa, y), (xb, y)]
        d = self._carril(a.fila, a)
        y1 = self.abajo[a.fila] + HUECO_Y / 2.0 + d
        inicio = [(xa + d, self.abajo[a.fila]), (xa + d, y1)]
        if a.fila == b.fila:
            return inicio + [(xb + d, y1), (xb + d, self.abajo[b.fila])]
        entrada = self.arriba[b.fila]
        paso = (ANCHO + HUECO_X) / 2.0
        candidatos = [xb, xa] + [xb + s * k * paso for k in range(1, 100) for s in (1, -1)]
        xc = next((x for x in candidatos if self._libre(x, a.fila, b.fila)), xb)
        if xc == xb:
            return inicio + [(xb + d, y1), (xb + d, entrada)]
        previa = max(e.fila for e in self.equipos if e.fila < b.fila)
        d2 = self._carril(previa, a)
        y2 = self.abajo[previa] + HUECO_Y / 2.0 + d2
        return inicio + [(xc + d, y1), (xc + d, y2), (xb + d2, y2), (xb + d2, entrada)]


# Ventana ----------------------------------------------------------------------
def duracion(s):
    s = int(s)
    if s < 60:
        return "{} s".format(s)
    if s < 3600:
        return "{} min {} s".format(s // 60, s % 60)
    return "{} h {} min".format(s // 3600, s % 3600 // 60)


def hora(t):
    hoy = time.strftime("%d/%m") == time.strftime("%d/%m", time.localtime(t))
    return time.strftime("%H:%M" if hoy else "%d/%m %H:%M", time.localtime(t))


class Ventana(object):
    def __init__(self, g, ruta):
        self.g, self.ruta = g, ruta
        self.monitor, self.plano = Monitor(), None
        self.error_conf, self.firma, self.win = None, None, None
        # Referencias vivas: si Python las libera, GTK llamaría a memoria inválida
        self._vivos = []
        self.recargar()
        self.monitor.arrancar()

    def conectar(self, objeto, senal, funcion, tipo=FN_SENAL):
        cb = tipo(funcion)
        self._vivos.append(cb)
        self.g.g_signal_connect_data(objeto, senal, C.cast(cb, P), None, None, 0)

    def ejecutar(self):
        app = self.g.gtk_application_new(APP_ID.encode(), 0)
        self.conectar(app, b"activate", self.activar)
        return self.g.g_application_run(app, 0, None)

    def activar(self, app, _datos):
        g = self.g
        if self.win:                 # ya estaba abierta: traerla al frente
            g.gtk_window_present(self.win)
            return
        prov = g.gtk_css_provider_new()
        g.gtk_css_provider_load_from_data(prov, CSS.encode(), -1, None)
        g.gtk_style_context_add_provider_for_screen(g.gdk_screen_get_default(), prov, 600)
        if os.path.exists(RUTA_ICONO):
            g.gtk_window_set_default_icon_from_file(RUTA_ICONO.encode(), None)

        self.win = g.gtk_application_window_new(app)
        self.barra = g.gtk_header_bar_new()
        g.gtk_header_bar_set_show_close_button(self.barra, 1)
        g.gtk_window_set_titlebar(self.win, self.barra)
        editar = g.gtk_button_new_with_label("Configurar".encode())
        g.gtk_widget_set_tooltip_text(editar, "Abre el archivo de equipos y direcciones".encode())
        self.conectar(editar, b"clicked", lambda *_: self.editar())
        g.gtk_header_bar_pack_end(self.barra, editar)

        self.area = g.gtk_drawing_area_new()
        g.gtk_widget_set_size_request(self.area, 560, 260)
        self.conectar(self.area, b"draw", self.dibujar, FN_DIBUJAR)
        self.abajo = g.gtk_drawing_area_new()
        g.gtk_widget_set_size_request(self.abajo, -1, 38)
        self.conectar(self.abajo, b"draw", self.pie, FN_DIBUJAR)

        # Campo de mensajes: solo lectura, pero se puede seleccionar y copiar
        texto = g.gtk_text_view_new()
        g.gtk_text_view_set_editable(texto, 0)
        g.gtk_text_view_set_cursor_visible(texto, 0)
        g.gtk_text_view_set_wrap_mode(texto, 3)
        for margen in (g.gtk_text_view_set_left_margin, g.gtk_text_view_set_right_margin):
            margen(texto, 16)
        for margen in (g.gtk_text_view_set_top_margin, g.gtk_text_view_set_bottom_margin):
            margen(texto, 10)
        self.mensajes, self.escrito = g.gtk_text_view_get_buffer(texto), None
        marco = g.gtk_scrolled_window_new(None, None)
        g.gtk_scrolled_window_set_policy(marco, 2, 1)
        g.gtk_widget_set_size_request(marco, -1, 138)
        g.gtk_container_add(marco, texto)

        columna = g.gtk_box_new(1, 0)
        g.gtk_box_pack_start(columna, self.area, 1, 1, 0)
        g.gtk_box_pack_start(columna, marco, 0, 0, 0)
        g.gtk_box_pack_start(columna, self.abajo, 0, 0, 0)
        g.gtk_container_add(self.win, columna)
        ancho = max(760, min(1240, int(self.plano.ancho) + 20)) if self.plano else 900
        alto = max(520, min(860, int(self.plano.alto) + 250)) if self.plano else 640
        g.gtk_window_set_default_size(self.win, ancho, alto)
        self.titular()
        self.avisar()
        cb = FN_RELOJ(self.tic)
        self._vivos.append(cb)
        g.g_timeout_add(500, cb, None)
        g.gtk_widget_show_all(self.win)

    def titular(self):
        t = self.monitor.conf.titulo.encode("utf-8")
        self.g.gtk_header_bar_set_title(self.barra, t)
        self.g.gtk_window_set_title(self.win, t)

    def tic(self, _datos):
        try:
            if self.recargar():
                self.titular()
            self.avisar()
        finally:
            self.g.gtk_widget_queue_draw(self.area)
            self.g.gtk_widget_queue_draw(self.abajo)
        return 1

    def avisar(self):
        """Actualiza el campo de mensajes solo si cambia, para no mover lo que se está leyendo."""
        m = self.monitor
        with m.cerrojo:
            if not m.conf.equipos:
                texto = ""
            elif m.parado()[1]:
                texto = '<span foreground="{}">Sin datos recientes de los equipos.</span>'.format(SUAVE)
            else:
                texto = redactar(m.conf, m.estados, analizar(m.conf, m.estados))
        if texto == self.escrito:
            return
        self.escrito, crudo = texto, texto.encode("utf-8")
        self.g.gtk_text_buffer_set_text(self.mensajes, b"", 0)
        posicion = C.create_string_buffer(256)       # GtkTextIter, con holgura
        self.g.gtk_text_buffer_get_start_iter(self.mensajes, posicion)
        self.g.gtk_text_buffer_insert_markup(self.mensajes, posicion, crudo, len(crudo))

    def recargar(self):
        """Vuelve a leer la configuración si el archivo ha cambiado."""
        try:
            s = os.stat(self.ruta)
            firma = (s.st_mtime, s.st_size, s.st_ino)
        except OSError:
            firma = 0
        if firma == self.firma:
            return False
        self.firma = firma
        try:
            conf = leer_conf(self.ruta)
        except ErrorConf as e:       # se conserva la última configuración buena
            self.error_conf = "Revisa estado-red.conf: {}.".format(e)
            return False
        self.error_conf, self.plano = None, Plano(conf)
        self.monitor.configurar(conf)
        return True

    def editar(self):
        for orden in ("gedit", "gnome-text-editor", "xdg-open"):
            if shutil.which(orden):
                subprocess.Popen([orden, self.ruta], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
        self.error_conf = "No se encuentra un editor de texto. El archivo es {}".format(self.ruta)

    # Dibujo
    def dibujar(self, _w, cr, _datos):
        g, p = self.g, Pincel(self.g, cr)
        w = g.gtk_widget_get_allocated_width(self.area)
        h = g.gtk_widget_get_allocated_height(self.area)
        p.color(FONDO)
        g.cairo_paint(cr)
        libre = h - self.aviso(p, w, h)
        if self.plano:
            pl = self.plano
            esc = min(w / pl.ancho, libre / pl.alto, 1.5)
            g.cairo_save(cr)
            g.cairo_translate(cr, (w - pl.ancho * esc) / 2.0, (libre - pl.alto * esc) / 2.0)
            g.cairo_scale(cr, esc, esc)
            g.cairo_translate(cr, -pl.x0, 0)
            m = self.monitor
            with m.cerrojo:
                sit, parado = analizar(m.conf, m.estados), m.parado()[1]
                self.enlaces(p, sit, parado)
                for e in pl.equipos:
                    self.tarjeta(p, e, sit[e], parado, pl.x[e] - ANCHO / 2.0, pl.arriba[e.fila],
                                 pl.abajo[e.fila] - pl.arriba[e.fila])
            g.cairo_restore(cr)
        return 1

    def enlaces(self, p, sit, parado):
        """Verde si hay conexión, rojo discontinuo si no. El verde va encima: en un
        tramo compartido solo queda en rojo la parte que pertenece a lo caído."""
        grupos = {GRIS: [], ROJO: [], VERDE: []}
        for (a, b), ruta in zip(self.monitor.conf.enlaces, self.plano.rutas):
            extremos = (sit[a], sit[b])
            if parado or (any(x.led is None for x in extremos)
                          and not any(x.led is False or x.cortado for x in extremos)):
                grupos[GRIS].append(ruta)
            elif any(x.led is False or x.cortado for x in extremos):
                grupos[ROJO].append(ruta)
            else:
                grupos[VERDE].append(ruta)
        for color in (GRIS, ROJO, VERDE):
            if color == VERDE and grupos[ROJO]:
                # tapa los huecos del trazo rojo que quede debajo
                p.lineas(grupos[VERDE], FONDO, 3.2)
            p.discontinua(color == ROJO)
            p.lineas(grupos[color], color, 2.2)
            p.discontinua(False)

    def tarjeta(self, p, e, sit, parado, x, y, alto):
        estados = [self.monitor.estados[ip] for ip in e.ips]
        caido = not parado and any(s.led is False for s in estados)
        ajeno = not parado and sit.causa not in (None, e)     # la avería está en otro
        if caido and not ajeno:
            p.caja(x - 5, y - 5, ANCHO + 10, alto + 10, 11, None, "#7d2f30", 3)
            p.caja(x, y, ANCHO, alto, 7, TARJETA_ROJA, ROJO, 2.4)
        elif ajeno:
            p.discontinua(True)
            p.caja(x, y, ANCHO, alto, 7, "#2b1f23", ROJO, 1.4)
            p.discontinua(False)
        else:
            p.caja(x, y, ANCHO, alto, 7, TARJETA, BORDE)
        dibujar_icono(p, e.tipo, x + 12, y + 11, 0.92, SUAVE)
        p.fuente(14, negrita=True)
        p.texto(x + 43, y + 27, e.nombre, TEXTO, ANCHO - 54)
        for i, (ip, s) in enumerate(zip(e.ips, estados)):
            yi = y + CABECERA + ALTO_IP * i
            led = None if parado else s.led     # sin datos recientes, en gris
            p.arco(x + 23, yi + 9, 6.5, {None: GRIS, True: VERDE, False: ROJO}[led], relleno=True)
            p.fuente(13, mono=True)
            p.texto(x + 43, yi + 13.5, ip, TEXTO, ANCHO - 50)
            p.fuente(11)
            if parado:
                detalle, color = "Sin datos recientes", SUAVE
            elif s.led is False and ajeno:
                detalle, color = "Sin conexión por " + sit.causa.nombre, ROJO_TEXTO
            elif s.led is False:
                detalle, color = "Sin respuesta desde " + hora(s.desde), ROJO_TEXTO
            elif s.fallos:
                detalle, color = "Sin respuesta, reintentando…", AMBAR
            elif s.led is None:
                detalle, color = "Comprobando…", SUAVE
            else:
                detalle = "Responde" if s.ms is None else (
                    ("{:.1f} ms" if s.ms < 100 else "{:.0f} ms").format(s.ms).replace(".", ","))
                color = SUAVE
                if ajeno:
                    detalle, color = detalle + " · rama de " + sit.causa.nombre, ROJO_TEXTO
            p.texto(x + 43, yi + 27.5, detalle, color, ANCHO - 48)

    def aviso(self, p, w, h):
        """Franja de aviso bajo el esquema, si hay algo que decir. Devuelve su alto."""
        m = self.monitor
        aviso = self.error_conf or m.error
        if not aviso and m.parado()[1]:
            aviso = "La comprobación está detenida: cierra la aplicación y vuelve a abrirla."
        if not aviso:
            return 0
        p.fuente(13)
        lineas = p.partir(aviso, w - 32)[:4]
        alto = 14 + 18 * len(lineas)
        p.color("#3a2f14")
        p.g.cairo_new_path(p.cr)
        p.g.cairo_rectangle(p.cr, 0, h - alto, w, alto)
        p.g.cairo_fill(p.cr)
        for i, t in enumerate(lineas):
            p.texto(16, h - alto + 20 + 18 * i, t, AMBAR, w - 32)
        return alto

    def pie(self, _w, cr, _datos):
        """Barra inferior: cuántas direcciones responden y tiempo desde el último ping."""
        p, m = Pincel(self.g, cr), self.monitor
        w = self.g.gtk_widget_get_allocated_width(self.abajo)
        with m.cerrojo:
            leds = [s.led for s in m.estados.values()]
            pasado, parado = m.parado()
        p.color(FONDO)
        self.g.cairo_paint(cr)
        p.linea([(0, .5), (w, .5)], BORDE, 1)
        if parado:
            derecha, color = "Sin hacer ping desde hace " + duracion(pasado), AMBAR
        elif m.ultimo is None:
            derecha, color = "Haciendo el primer ping…", SUAVE
        else:
            derecha, color = "Último ping hace " + duracion(pasado), TEXTO
        p.fuente(13)
        p.texto(w - 16, 24, derecha, color, derecha=True)
        if leds and not parado:
            p.texto(16, 24, "{} de {} direcciones responden".format(leds.count(True), len(leds)),
                    ROJO_TEXTO if False in leds else SUAVE, w - 60 - p.ancho(derecha))
        return 1


# Menú de aplicaciones ----------------------------------------------------------
DATOS = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
RUTA_LANZADOR = os.path.join(DATOS, "applications", APP_ID + ".desktop")
RUTA_ICONO = os.path.join(DATOS, "icons", APP_ID + ".svg")


def escribir(ruta, texto):
    try:
        with open(ruta, encoding="utf-8") as f:
            if f.read() == texto:
                return
    except (OSError, UnicodeDecodeError):
        pass
    carpeta = os.path.dirname(ruta)
    if not os.path.isdir(carpeta):
        os.makedirs(carpeta)
    with open(ruta, "w", encoding="utf-8") as f:
        f.write(texto)


def poner_en_menu():
    python = "/usr/libexec/platform-python"
    if not os.path.exists(python):
        python = sys.executable
    # Dos niveles de escape: el del argumento y el del propio archivo .desktop
    ruta = re.sub(r'([\\"`$])', r"\\\1", RUTA).replace("\\", "\\\\").replace("%", "%%")
    escribir(RUTA_ICONO, ICONO_SVG)
    escribir(RUTA_LANZADOR, "\n".join([
        "[Desktop Entry]", "Type=Application", "Name=" + NOMBRE,
        "Comment=Comprueba si responden los equipos de la red",
        'Exec={} "{}"'.format(python, ruta), "Icon=" + RUTA_ICONO, "Terminal=false",
        "Categories=Utility;", "Keywords=red;ping;ip;equipos;network;",
        "StartupWMClass=" + APP_ID, ""]))


def main():
    if "--quitar-menu" in sys.argv[1:]:
        for ruta in (RUTA_LANZADOR, RUTA_ICONO):
            if os.path.exists(ruta):
                os.remove(ruta)
        print("Quitado del menú. Para borrar la herramienta, elimina su carpeta.")
        return 0
    if len(sys.argv) > 1:
        print(__doc__)
        return 0
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        sys.stderr.write("Hay que abrirlo desde el escritorio gráfico, no desde una consola remota.\n")
        return 1
    try:
        g = cargar()
    except (OSError, AttributeError) as e:
        sys.stderr.write("Falta GTK 3 (paquete gtk3). ¿Tiene escritorio este servidor?\n{}\n".format(e))
        return 1
    ruta = ruta_conf()
    try:
        if not os.path.exists(ruta):
            escribir(ruta, CONF_EJEMPLO)
        poner_en_menu()
    except OSError as e:
        sys.stderr.write("Aviso: no se ha podido escribir {}: {}\n".format(e.filename, e.strerror))
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    g.g_set_prgname(APP_ID.encode())
    g.g_set_application_name(NOMBRE.encode())
    codigo = Ventana(g, ruta).ejecutar()
    sys.stdout.flush()
    os._exit(codigo)   # no esperar a los pings que queden en curso


if __name__ == "__main__":
    sys.exit(main())
