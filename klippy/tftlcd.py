# Kobra Go: штатний 2.4" TFT (ST7789-сумісний, 320x240) + енкодер під Klipper.
#
# Дані йдуть тим самим серійним каналом, що й рух, тому:
#  - поки голова рухається, екран оновлюється рідко (print_update_interval) і
#    лише ті поля, що змінились; коли руху нема (простій, нагрів, очікування) —
#    часто (idle_update_interval), навіть якщо друк уже запущено;
#  - заставка і повні перемальовки — тільки коли принтер не друкує.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import base64, collections, logging, time, zlib
from . import bus
from . import tftlcd_assets as assets

VERSION = "0.2.7"
W, H = 320, 240
CHUNK = 32  # байт даних в одному повідомленні MCU (≤0.5 мс роботи плати)
FILL_STEP = 128  # пікселів на одну команду заливки
# Як у штатних дисплеях/neopixel: слати лише коли канал вільний від руху
BACKGROUND_PRIORITY_CLOCK = 0x7fffffff00000000
BG_PRIO = {"reqclock": BACKGROUND_PRIORITY_CLOCK}


def rgb(h):
    h = h.lstrip('#')
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


def _unrgb(c):
    return ((c >> 11) << 3, ((c >> 5) & 0x3F) << 2, (c & 0x1F) << 3)


def blend(c1, c2, a):
    r1, g1, b1 = _unrgb(c1)
    r2, g2, b2 = _unrgb(c2)
    m = lambda x, y: int(x + (y - x) * a)
    return (((m(r1, r2) & 0xF8) << 8) | ((m(g1, g2) & 0xFC) << 3)
            | (m(b1, b2) >> 3))


BG = rgb('#0b0f17')
PANEL = rgb('#151c2a')
FG = rgb('#ffffff')
DIM = rgb('#7d8796')
ORANGE = rgb('#ff8c2a')
CYAN = rgb('#38c6f4')
GREEN = rgb('#3ddc84')
RED = rgb('#ff4d4f')
YELLOW = rgb('#ffd166')
SEL = rgb('#26344d')

# ST7789-сумісна ініціалізація з прошивки Anycubic для Kobra Go
INIT_SEQ = [
    (0x11, [], 0.12),
    (0x36, [0xb0], 0), (0x3a, [0x05], 0),
    (0xb2, [0x05, 0x05, 0x00, 0x33, 0x33], 0), (0xb7, [0x35], 0),
    (0xbb, [0x28], 0), (0xc0, [0x2c], 0), (0xc2, [0x01], 0),
    (0xc3, [0x0b], 0), (0xc4, [0x20], 0), (0xc6, [0x0f], 0),
    (0xd0, [0xa4, 0xa1], 0),
    (0xe0, [0xd0, 0x01, 0x08, 0x0f, 0x11, 0x2a, 0x36, 0x55, 0x44, 0x3a,
            0x0b, 0x06, 0x11, 0x20], 0),
    (0xe1, [0xd0, 0x02, 0x07, 0x0a, 0x0b, 0x18, 0x34, 0x43, 0x4a, 0x2b,
            0x1b, 0x1c, 0x22, 0x1f], 0),
    (0x29, [], 0),
]


def _pack2(px):
    """Список 2-бітних значень (довжина кратна 4) → байти, старші біти — лівіше."""
    return bytes((px[i] << 6) | (px[i + 1] << 4) | (px[i + 2] << 2) | px[i + 3]
                 for i in range(0, len(px), 4))


class Font:
    """Моноширинний 2 bpp шрифт; ширина клітинки кратна 4 пікселям.

    Кожен гліф зберігаємо як h рядків уже запакованих байтів, тож текст
    збирається склеюванням байтів, без циклу по пікселях (на слабкому хості
    попіксельна збірка займала 23–30 мс на рядок і зривала G28).
    """
    missing = set()

    def __init__(self, d):
        self.w, self.h = d['w'], d['h']
        assert self.w % 4 == 0
        data = zlib.decompress(base64.b64decode(d['data']))
        n = self.w * self.h
        self.rows = {}
        for i, c in enumerate(d['chars']):
            g = data[i * n:(i + 1) * n]
            self.rows[c] = [_pack2(g[r * self.w:(r + 1) * self.w])
                            for r in range(self.h)]
        self.blank = [bytes(self.w // 4)] * self.h

    def glyph_rows(self, c):
        g = self.rows.get(c)
        if g is None:
            Font.missing.add(c)
            g = self.rows.get(c.upper()) or self.rows.get('?') or self.blank
        return g


class TftLcd:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.name = config.get_name()
        self.spi = bus.MCU_SPI_from_config(config, 0, default_speed=8000000)
        self.mcu = self.spi.get_mcu()
        self.oid = self.mcu.create_oid()
        ppins = self.printer.lookup_object('pins')
        dc = ppins.lookup_pin(config.get('dc_pin'))
        bl_name = config.get('backlight_pin', None)
        bl = ppins.lookup_pin(bl_name) if bl_name else None
        for p in (dc, bl):
            if p is not None and p['chip'] is not self.mcu:
                raise config.error("tftlcd: pins must be on the same mcu")
        self.mcu.add_config_cmd(
            "config_tftlcd oid=%d spi_oid=%d dc_pin=%s has_bl=%d bl_pin=%s"
            % (self.oid, self.spi.get_oid(), dc['pin'], 1 if bl else 0,
               bl['pin'] if bl else dc['pin']))
        self.mcu.register_config_callback(self._build_config)
        self.idle_interval = config.getfloat('idle_update_interval', 1.,
                                             minval=0.5)
        self.print_interval = config.getfloat('print_update_interval', 10.,
                                              minval=2.)
        self.splash_time = config.getfloat('splash_time', 4., minval=0.)
        self.menu_timeout = config.getfloat('menu_timeout', 20., minval=5.)
        self.fonts = {k: Font(v) for k, v in assets.FONTS.items()}
        self.cmd_cmd = self.cmd_pal = self.cmd_fill = self.cmd_draw = None
        self.cache = {}
        self._meta_path = self._meta = None  # кеш меж G-code поточного файлу
        self.cur_pal = None
        self.mode = 'off'  # off / splash / status / menu
        self.menu_items = []
        self.menu_sel = 0
        self.menu_last = 0.
        self.edit = None  # (назва, getter, step_fn)
        self.gcode_queue = []
        self.timer = self.reactor.register_timer(self._tick)
        self.txq = collections.deque()
        self.tx_running = False
        # енкодер (необов'язковий)
        enc = config.get('encoder_pins', None)
        click = config.get('click_pin', None)
        if enc or click:
            buttons = self.printer.load_object(config, 'buttons')
            if enc:
                pins = [p.strip() for p in enc.split(',')]
                if len(pins) != 2:
                    raise config.error("tftlcd: encoder_pins needs 2 pins")
                buttons.register_rotary_encoder(
                    pins[0], pins[1], self._enc_cw, self._enc_ccw,
                    config.getint('encoder_steps_per_detent', 4,
                                  minval=2, maxval=4))
            if click:
                buttons.register_button_push(click, self._enc_click)
        self.printer.register_event_handler("klippy:ready", self._ready)
        # G28 і зондування йдуть drip-рухами з запасом ~0.1 с: на цей час
        # екран мовчить повністю (і хост, і канал вільні для кроків)
        self.suspend = 0
        self.suspend_since = 0.
        for ev in ("homing:home_rails_begin", "homing:homing_move_begin"):
            self.printer.register_event_handler(ev, self._suspend_on)
        for ev in ("homing:home_rails_end", "homing:homing_move_end"):
            self.printer.register_event_handler(ev, self._suspend_off)
        gcode = self.printer.lookup_object('gcode')
        gcode.register_command("TFTLCD_SPLASH", self.cmd_SPLASH,
                               desc="Показати заставку на екрані принтера")
        gcode.register_command("TFTLCD_REDRAW", self.cmd_REDRAW,
                               desc="Перемалювати екран принтера")
        gcode.register_command("TFTLCD_INPUT", self.cmd_INPUT,
                               desc="Імітувати енкодер: ACTION=cw|ccw|click")

    # ---------------------------------------------------------------- MCU
    def _spi_regs(self, params):
        logging.info("tftlcd: spi2_regs %s", " ".join(
            "%s=0x%x" % (k, v) for k, v in sorted(params.items())
            if isinstance(v, int)))

    def _build_config(self):
        # spi2_regs (діагностика плати) Klipper і так пише в лог як «got {...}»
        cq = self.spi.get_command_queue()
        self.cmd_cmd = self.mcu.lookup_command(
            "tftlcd_cmd oid=%c cmd=%c data=%*s", cq=cq)
        self.cmd_pal = self.mcu.lookup_command(
            "tftlcd_palette oid=%c start=%c data=%*s", cq=cq)
        self.cmd_fill = self.mcu.lookup_command(
            "tftlcd_fill oid=%c color=%hu count=%u", cq=cq)
        self.cmd_draw = self.mcu.lookup_command(
            "tftlcd_draw oid=%c bpp=%c skip=%c data=%*s", cq=cq)

    def _q(self, cmd, args):
        """Не шлемо одразу: складаємо в чергу, відправник шле по одному."""
        self.txq.append((cmd, args))
        if not self.tx_running:
            self.tx_running = True
            self.reactor.register_callback(self._tx_loop)

    def _tx_loop(self, eventtime):
        """Строго одне повідомлення екрана в польоті: шлемо і чекаємо ACK
        від плати, лише потім наступне. У черзі Klipper ніколи не буває
        більше одного пакета екрана (~2 мс каналу), тож кроки моторів не
        можуть застрягнути за екраном незалежно від пріоритетів черги.
        (0.2.3–0.2.4 дозували за темпом/ready_bytes — не спрацювало:
        лічильник відстає, у черзі осідало до 24 КБ і G28 падав.)"""
        try:
            while self.txq:
                if self.suspend:
                    self.reactor.pause(self.reactor.monotonic() + .05)
                    continue
                cmd, args = self.txq.popleft()
                cmd.send_wait_ack(args, reqclock=BACKGROUND_PRIORITY_CLOCK)
        except Exception:
            logging.exception("tftlcd: send failed, dropping %d messages",
                              len(self.txq))
            self.txq.clear()
            self.mode = 'off'
        finally:
            self.tx_running = False

    def _send_cmd(self, cmd, data=()):
        self._q(self.cmd_cmd, [self.oid, cmd, bytes(data)])

    def _window(self, x, y, w, h):
        x1, y1 = x + w - 1, y + h - 1
        self._send_cmd(0x2a, [x >> 8, x & 0xff, x1 >> 8, x1 & 0xff])
        self._send_cmd(0x2b, [y >> 8, y & 0xff, y1 >> 8, y1 & 0xff])
        self._send_cmd(0x2c)

    def _palette(self, colors, start=0):
        key = (start, tuple(colors))
        if self.cur_pal == key:
            return
        self.cur_pal = key
        data = bytearray()
        for c in colors:
            data += bytes([c >> 8, c & 0xff])
        for i in range(0, len(data), CHUNK):
            self._q(self.cmd_pal,
                    [self.oid, start + i // 2, bytes(data[i:i + CHUNK])])

    def fill(self, x, y, w, h, color):
        if w <= 0 or h <= 0:
            return
        self._window(x, y, w, h)
        total = w * h
        while total:
            n = min(FILL_STEP, total)
            self._q(self.cmd_fill, [self.oid, color, n])
            total -= n

    def _stream(self, bpp, idx):
        """idx — список індексів палітри, по пікселю."""
        per = 8 // bpp
        packed = bytearray()
        for i in range(0, len(idx), per):
            b = 0
            for j in range(per):
                v = idx[i + j] if i + j < len(idx) else 0
                b = (b << bpp) | v
            packed.append(b)
        rem = (-len(idx)) % per
        for i in range(0, len(packed), CHUNK):
            part = bytes(packed[i:i + CHUNK])
            skip = rem if i + CHUNK >= len(packed) else 0
            self._q(self.cmd_draw, [self.oid, bpp, skip, part])

    def text(self, x, y, s, font='S', fg=FG, bg=BG, width=None, align='l'):
        """Текст 2 bpp зі згладжуванням; width — у символах (доповнює)."""
        f = self.fonts[font]
        if width is not None:
            s = s[:width]
            pad = width - len(s)
            if align == 'r':
                s = ' ' * pad + s
            elif align == 'c':
                s = ' ' * (pad // 2) + s + ' ' * (pad - pad // 2)
            else:
                s = s + ' ' * pad
        if not s:
            return
        self._palette([bg, blend(bg, fg, .4), blend(bg, fg, .75), fg])
        gl = [f.glyph_rows(c) for c in s]
        data = b''.join(b''.join(g[r] for g in gl) for r in range(f.h))
        self._window(x, y, f.w * len(s), f.h)
        for i in range(0, len(data), CHUNK):
            self._q(self.cmd_draw, [self.oid, 2, 0, data[i:i + CHUNK]])

    # ------------------------------------------------------------ helpers
    def _printing(self):
        ps = self.printer.lookup_object('print_stats', None)
        if ps is None:
            return False
        return ps.get_status(self.reactor.monotonic())['state'] == 'printing'

    def _moving(self, eventtime):
        """Голова має рух у черзі або ще виконує його (з запасом 0.3 с).
        Саме рух чутливий до трафіку екрана (Timer too close на G28, CHANGELOG 0.1–0.2.5);
        очікування нагріву чи паузи в G-code — ні."""
        th = self.printer.lookup_object('toolhead', None)
        if th is None:
            return True
        print_time, est_print_time, lookahead_empty = th.check_busy(eventtime)
        return not lookahead_empty or print_time > est_print_time - 0.3

    def _busy(self):
        """Принтер щось виконує: друк, G28, рух, будь-який G-code."""
        if self._printing():
            return True
        it = self.printer.lookup_object('idle_timeout', None)
        if it is None:
            return False
        return it.get_status(self.reactor.monotonic())['state'] == 'Printing'

    def _field(self, key, x, y, s, **kw):
        """Малює текст, лише якщо він змінився з минулого разу."""
        sig = (s, kw.get('fg', FG), kw.get('bg', BG))
        if self.cache.get(key) == sig:
            return
        self.cache[key] = sig
        self.text(x, y, s, **kw)

    def _suspend_on(self, *args):
        if not self.suspend:
            self.suspend_since = self.reactor.monotonic()
        self.suspend += 1

    def _suspend_off(self, *args):
        self.suspend = max(0, self.suspend - 1)

    def _ready(self):
        self.reactor.update_timer(self.timer, self.reactor.NOW)

    # -------------------------------------------------------------- screens
    def _init_display(self, stage):
        """stage 0: sleep out (потім пауза 120 мс), stage 1: решта."""
        self.cur_pal = None
        if stage == 0:
            self._send_cmd(*INIT_SEQ[0][:2])
            return
        for cmd, data, delay in INIT_SEQ[1:]:
            self._send_cmd(cmd, data)

    def show_splash(self):
        sp = assets.SPLASH
        data = zlib.decompress(base64.b64decode(sp['data']))
        self._palette(sp['palette'])
        self._window(0, 0, sp['w'], sp['h'])
        for i in range(0, len(data), CHUNK):
            self._q(self.cmd_draw, [self.oid, 4, 0, data[i:i + CHUNK]])
        self.mode = 'splash'

    def _status_frame(self):
        self.cache = {}
        self.fill(0, 0, W, H, BG)
        self.fill(0, 0, W, 30, PANEL)
        self.text(8, 40, "СОПЛО", 'S', DIM, BG)
        self.text(8, 98, "СТІЛ", 'S', DIM, BG)
        self.fill(8, 150, 304, 1, PANEL)
        self.mode = 'status'

    def _fmt_time(self, sec):
        sec = int(max(0, sec))
        h, m = divmod(sec // 60, 60)
        return "%d:%02d" % (h, m)

    def _fmt_human(self, t, sec=False):
        """«35хв», «1г05»; sec=True — «3:12» (хв:с) до години.
        Коротко, бо рядок статусу — 25 символів."""
        t = int(max(0, t))
        if t >= 3600:
            h, m = divmod((t + 30) // 60, 60)
            return "%dг%02d" % (h, m)
        if sec:
            return "%d:%02d" % divmod(t, 60)
        return "%dхв" % ((t + 30) // 60)

    def _job_meta(self, path):
        """Межі G-code у файлі й загальний філамент, як у метаданих Moonraker.

        Читається один раз на файл: перші/останні 128 КБ, кілька мс.
        Повертає (start_byte, end_byte, filament_total_mm або 0)."""
        if not path:
            return None
        if self._meta_path == path:
            return self._meta
        meta = None
        try:
            with open(path, 'rb') as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(0)
                head = f.read(131072)
                start, pos = 0, 0
                for line in head.split(b'\n'):
                    s = line.strip()
                    if s and not s.startswith(b';'):
                        start = pos
                        break
                    pos += len(line) + 1
                tpos = max(0, size - 131072)
                f.seek(tpos)
                tail = f.read()
            end, fil = size, 0.
            lines = tail.split(b'\n')
            offs, p = [], tpos
            for line in lines:
                offs.append(p)
                p += len(line) + 1
            for line in lines:
                if line.startswith(b'; filament used [mm]'):
                    try:
                        fil = float(line.split(b'=')[1].split(b',')[0])
                    except (IndexError, ValueError):
                        pass
                    break
            for i in range(len(lines) - 1, -1, -1):
                s = lines[i].strip()
                if s and not s.startswith(b';'):
                    end = min(size, offs[i] + len(lines[i]) + 1)
                    break
            if end > start:
                meta = (start, end, fil)
        except (IOError, OSError):
            logging.exception("tftlcd: не вдалося прочитати %s", path)
        self._meta_path, self._meta = path, meta
        return meta

    def _job_times(self, eventtime, pst):
        """(прогрес 0..1, залишок с або None, підготовка с) — як у Mainsail:
        прогрес по файлу лише в межах G-code; залишок — середнє оцінок
        «за файлом» і «за філаментом»; підготовка = total − print."""
        vsd = self.printer.lookup_object('virtual_sdcard', None)
        vst = vsd.get_status(eventtime) if vsd else {}
        prog = vst.get('progress', 0.)
        meta = self._job_meta(vst.get('file_path'))
        if meta:
            start, end, _ = meta
            pos = vst.get('file_position', 0)
            prog = min(1., max(0., float(pos - start) / (end - start)))
        dur = pst.get('print_duration', 0.)
        prep = max(0., pst.get('total_duration', 0.) - dur)
        ests = []
        if dur > 0 and prog > 0:
            ests.append(dur / prog - dur)
        fil_total = meta[2] if meta else 0.
        used = pst.get('filament_used', 0.)
        if dur > 0 and fil_total > 0 and used > 0:
            ests.append(dur / (used / fil_total) - dur)
        left = sum(ests) / len(ests) if ests else None
        return prog, left, prep

    def _draw_status(self, eventtime):
        p = self.printer
        ext = p.lookup_object('extruder').get_status(eventtime)
        bedo = p.lookup_object('heater_bed', None)
        bed = bedo.get_status(eventtime) if bedo else None
        ps = p.lookup_object('print_stats', None)
        pst = ps.get_status(eventtime) if ps else {'state': 'standby'}
        state = pst['state']
        names = {'printing': ("ДРУК", ORANGE), 'paused': ("ПАУЗА", YELLOW),
                 'complete': ("ГОТОВО", GREEN), 'cancelled': ("СКАСОВАНО", DIM),
                 'error': ("ПОМИЛКА", RED), 'standby': ("ГОТОВИЙ", GREEN)}
        sname, scol = names.get(state, (state.upper(), FG))
        self._field('state', 8, 3, "• " + sname, font='S', fg=scol, bg=PANEL,
                    width=14)
        self._field('clock', 252, 3, time.strftime("%H:%M"), font='S',
                    fg=DIM, bg=PANEL, width=5)

        def temp_row(key, y, st):
            if st is None:
                return
            cur, tgt = st['temperature'], st['target']
            col = ORANGE if tgt > 0 else CYAN if cur < 40 else FG
            self._field(key + 'v', 92, y, "%3d" % round(cur), font='L',
                        fg=col, bg=BG, width=3)
            t = "/%d°" % round(tgt) if tgt > 0 else " вимк"
            self._field(key + 't', 192, y + 12, t, font='M', fg=DIM, bg=BG,
                        width=6)
        temp_row('ext', 30, ext)
        temp_row('bed', 88, bed)

        if state in ('printing', 'paused'):
            prog, left, prep = self._job_times(eventtime, pst)
            pct = int(prog * 100)
            bar = int(304 * prog)
            if self.cache.get('bar') != bar:
                old = self.cache.get('bar', 0)
                if bar < old:
                    self.fill(8, 158, 304, 12, PANEL)
                    old = 0
                self.fill(8 + old, 158, bar - old, 12, ORANGE)
                if old == 0:
                    self.fill(8 + bar, 158, 304 - bar, 12, PANEL)
                self.cache['bar'] = bar
            info = pst.get('info') or {}
            layer = ""
            if info.get('current_layer') is not None:
                layer = "  %s/%s" % (info.get('current_layer'),
                                     info.get('total_layer') or '?')
            dur = pst.get('print_duration', 0.)
            hm = self._fmt_human
            t1 = "%d%%" % pct
            if left is not None:
                t1 += "  ще ~%s" % hm(left)
            self._field('l1', 8, 176, t1 + layer, width=25)
            if dur <= 0:
                # ще не видавив жодного мм: нагрів, хомінг, карта
                t2 = "підготовка %s" % hm(prep, sec=True)
            else:
                t2 = "друк %s  підг %s" % (hm(dur), hm(prep))
            self._field('l2', 8, 204, t2, width=25, fg=DIM)
        else:
            if 'bar' in self.cache:
                self.fill(8, 158, 304, 12, BG)
                del self.cache['bar']
            th = p.lookup_object('toolhead').get_status(eventtime)
            z = th['position'][2]
            homed = th.get('homed_axes', '')
            fan = p.lookup_object('fan', None)
            fsp = fan.get_status(eventtime)['speed'] if fan else 0.
            zs = ("Z %.2f" % z) if 'z' in homed else "Z —"
            self._field('l1', 8, 176, "%s   вент %d%%" % (zs, fsp * 100),
                        width=25)
            ds = p.lookup_object('display_status', None)
            msg = ds.get_status(eventtime).get('message') if ds else None
            fn = pst.get('filename') or ''
            self._field('l2', 8, 204, msg or (fn and "останній: " + fn)
                        or "Крутни ручку — меню", width=25, fg=DIM)

    # ----------------------------------------------------------------- menu
    def _menu_items(self):
        st = self.printer.lookup_object('print_stats').get_status(
            self.reactor.monotonic())['state']
        items = [("◀ Назад", self._menu_close)]
        if st in ('printing', 'paused'):
            # під час друку — лише те, що реально потрібно біля принтера
            items += [
                ("Z-зсув (бебістеп)", lambda: self._start_edit('z')),
                ("Продовжити" if st == 'paused' else "Пауза",
                 lambda: self._run("RESUME" if st == 'paused' else "PAUSE")),
                ("Скасувати друк", self._confirm_cancel),
            ]
        else:
            items += [
                ("Нагріти PLA", lambda: self._run(
                    "M140 S60\nM104 S200")),
                ("Нагріти PETG", lambda: self._run(
                    "M140 S80\nM104 S235")),
                ("Охолодити", lambda: self._run("TURN_OFF_HEATERS\nM107")),
                ("Додому (G28)", lambda: self._run("G28")),
                ("Вимкнути мотори", lambda: self._run("M84")),
                ("Z-зсув", lambda: self._start_edit('z')),
            ]
        return items

    def _menu_open(self):
        self.menu_items = self._menu_items()
        self.menu_sel = min(self.menu_sel, len(self.menu_items) - 1)
        self.edit = None
        self.mode = 'menu'
        self.fill(0, 0, W, H, BG)
        self.fill(0, 0, W, 30, PANEL)
        self.text(8, 3, "МЕНЮ", 'S', ORANGE, PANEL)
        self.cache = {}
        self._draw_menu()

    def _draw_menu(self):
        f = self.fonts['M']
        rows = (H - 34) // f.h
        top = max(0, min(self.menu_sel - rows // 2,
                         len(self.menu_items) - rows))
        for r in range(rows):
            i = top + r
            label = self.menu_items[i][0] if i < len(self.menu_items) else ""
            bg = SEL if i == self.menu_sel else BG
            fg = FG if i == self.menu_sel else DIM
            self._field('m%d' % r, 4, 34 + r * f.h, " " + label, font='M',
                        fg=fg, bg=bg, width=18)

    def _menu_close(self):
        self.edit = None
        self._status_frame()
        self._draw_status(self.reactor.monotonic())

    def _confirm_cancel(self):
        self.menu_items = [("◀ Ні, назад", self._menu_open),
                           ("✓ Так, скасувати", lambda: (
                               self._run("CANCEL_PRINT"), self._menu_close()))]
        self.menu_sel = 0
        self.cache = {}
        self.fill(0, 34, W, H - 34, BG)
        self._draw_menu()

    def _edit_value(self, what):
        now = self.reactor.monotonic()
        gm = self.printer.lookup_object('gcode_move').get_status(now)
        if what == 'z':
            return "Z-зсув", "%+.3f мм" % gm['homing_origin'][2]
        if what == 'speed':
            return "Швидкість", "%d%%" % round(gm['speed_factor'] * 100)
        fan = self.printer.lookup_object('fan', None)
        sp = fan.get_status(now)['speed'] if fan else 0.
        return "Вентилятор", "%d%%" % round(sp * 100)

    def _start_edit(self, what):
        self.edit = what
        self.fill(0, 34, W, H - 34, BG)
        self.cache = {}
        self._draw_edit()

    def _draw_edit(self):
        title, val = self._edit_value(self.edit)
        self._field('et', 8, 50, title, font='M', fg=DIM, width=18)
        self._field('ev', 8, 100, val, font='M', fg=ORANGE, width=18)
        self._field('eh', 8, 200, "крути — змінити, тисни — ок", font='S',
                    fg=DIM, width=25)

    def _edit_step(self, d):
        if self.edit == 'z':
            self._run("SET_GCODE_OFFSET Z_ADJUST=%.3f MOVE=1" % (d * 0.01))
        elif self.edit == 'speed':
            now = self.reactor.monotonic()
            gm = self.printer.lookup_object('gcode_move').get_status(now)
            v = max(10, min(300, round(gm['speed_factor'] * 100) + 5 * d))
            self._run("M220 S%d" % v)
        elif self.edit == 'fan':
            now = self.reactor.monotonic()
            fan = self.printer.lookup_object('fan', None)
            sp = fan.get_status(now)['speed'] if fan else 0.
            v = max(0, min(100, round(sp * 100) + 5 * d))
            self._run("M106 S%d" % round(v * 2.55))
        self.reactor.register_callback(lambda e: self._draw_edit())

    # ------------------------------------------------------------- encoder
    def _enc(self, d):
        self.menu_last = self.reactor.monotonic()
        if self.suspend:
            return
        if self.mode == 'status':
            self._menu_open()
            return
        if self.mode != 'menu':
            return
        if self.edit:
            self._edit_step(d)
            return
        n = len(self.menu_items)
        self.menu_sel = (self.menu_sel + d) % n
        self._draw_menu()

    def _enc_cw(self, eventtime):
        self._enc(1)

    def _enc_ccw(self, eventtime):
        self._enc(-1)

    def _enc_click(self, eventtime):
        self.menu_last = self.reactor.monotonic()
        if self.suspend:
            return
        if self.mode == 'status':
            self._menu_open()
        elif self.mode == 'menu':
            if self.edit:
                self._menu_open()
            else:
                self.menu_items[self.menu_sel][1]()

    def _run(self, script):
        self.gcode_queue.append(script)
        if len(self.gcode_queue) == 1:
            self.reactor.register_callback(self._dispatch_gcode)

    def _dispatch_gcode(self, eventtime):
        gcode = self.printer.lookup_object('gcode')
        while self.gcode_queue:
            script = self.gcode_queue[0]
            try:
                gcode.run_script(script)
            except Exception:
                logging.exception("tftlcd: script failed: %s", script)
            self.gcode_queue.pop(0)

    # ---------------------------------------------------------------- timer
    def _tick(self, eventtime):
        if self.suspend:
            # запобіжник: якщо подія «кінець» загубилась (помилка хомінгу)
            if eventtime - self.suspend_since < 300.:
                return eventtime + .5
            logging.warning("tftlcd: suspend stuck, resetting")
            self.suspend = 0
        t0 = time.perf_counter()
        try:
            return self._tick_inner(eventtime)
        finally:
            dt = (time.perf_counter() - t0) * 1000.
            if dt > 20. and self.mode != 'init':
                logging.warning("tftlcd: slow update %.1f ms (mode %s)",
                                dt, self.mode)

    def _tick_inner(self, eventtime):
        # дозатор ще не віддав попередній кадр — не накопичуємо нові дані
        if len(self.txq) > 200 and self.mode in ('status', 'menu'):
            return eventtime + 1.
        try:
            if self.mode == 'off':
                self._init_display(0)
                self.mode = 'init'
                return eventtime + .25
            if self.mode == 'init':
                self._init_display(1)
                if self.splash_time > 0:
                    self.show_splash()
                    return self.reactor.monotonic() + self.splash_time + 3.
                self._status_frame()
            if self.mode == 'splash':
                self._status_frame()
            if self.mode == 'menu':
                # автозакриття (повний кадр) — лише в простої; саме воно
                # колись зупинило G28 (див. CHANGELOG 0.1.1)
                if (eventtime - self.menu_last > self.menu_timeout
                        and not self._busy()):
                    self._menu_close()
                elif self.edit:
                    self._draw_edit()
                return eventtime + 1.
            self._draw_status(eventtime)
        except Exception:
            logging.exception("tftlcd: update failed")
            return eventtime + 30.
        # часто, якщо голова стоїть (простій, нагрів на старті друку, M109/M190);
        # рідко — лише поки є рух
        slow = self._busy() and self._moving(eventtime)
        return eventtime + (self.print_interval if slow else self.idle_interval)

    # --------------------------------------------------------------- gcode
    def cmd_SPLASH(self, gcmd):
        if self._busy():
            raise gcmd.error("Принтер зайнятий — заставка лише в простої")
        self.show_splash()
        self.reactor.update_timer(
            self.timer, self.reactor.monotonic() + self.splash_time + 3.)

    def cmd_REDRAW(self, gcmd):
        if self._busy():
            raise gcmd.error("Принтер зайнятий — повна перемальовка лише в простої")
        self.mode = 'off'
        self.reactor.update_timer(self.timer, self.reactor.NOW)


    def cmd_INPUT(self, gcmd):
        act = gcmd.get('ACTION', 'click').lower()
        now = self.reactor.monotonic()
        if act == 'cw':
            self._enc_cw(now)
        elif act == 'ccw':
            self._enc_ccw(now)
        elif act == 'click':
            self._enc_click(now)
        else:
            raise gcmd.error("ACTION: cw, ccw або click")


def load_config(config):
    return TftLcd(config)
