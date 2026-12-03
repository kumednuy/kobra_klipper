#!/usr/bin/env python3
"""Офлайн-емулятор: ганяє tftlcd.py з фейковим Klipper і MCU, малює PPM.

Використання: python3 -I tools/emulate.py <out_dir>
Створює splash.ppm, status_idle.ppm, status_print.ppm, menu.ppm
"""
import os, sys, types, importlib.util

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp"


class FakeLCD:
    """Повторює логіку src/tftlcd.c + ST7789 RAMWR."""
    def __init__(self):
        self.fb = [[0] * 320 for _ in range(240)]
        self.pal = [0] * 16
        self.pal[1] = 0xffff
        self.win = (0, 0, 319, 239)
        self.cur = None
        self.last_cmd = None
        self.bytes_sent = 0

    def _px(self, c):
        x0, y0, x1, y1 = self.win
        x, y = self.cur
        if 0 <= y < 240 and 0 <= x < 320:
            self.fb[y][x] = c
        x += 1
        if x > x1:
            x = x0
            y += 1
        self.cur = (x, y)

    def cmd(self, cmd, data):
        self.bytes_sent += 8 + len(data)
        if cmd == 0x2a:
            self.cx = (data[0] << 8 | data[1], data[2] << 8 | data[3])
        elif cmd == 0x2b:
            cy = (data[0] << 8 | data[1], data[2] << 8 | data[3])
            self.win = (self.cx[0], cy[0], self.cx[1], cy[1])
        elif cmd == 0x2c:
            self.cur = (self.win[0], self.win[1])

    def palette(self, start, data):
        self.bytes_sent += 8 + len(data)
        for i in range(0, len(data) - 1, 2):
            self.pal[start + i // 2] = data[i] << 8 | data[i + 1]

    def fill(self, color, count):
        self.bytes_sent += 10
        for _ in range(count):
            self._px(color)

    def draw(self, bpp, skip, data):
        self.bytes_sent += 9 + len(data)
        per = 8 // bpp
        total = len(data) * per - skip
        for p in range(total):
            b = data[p // per]
            sh = 8 - bpp * (1 + p % per)
            self._px(self.pal[(b >> sh) & ((1 << bpp) - 1)])

    def save(self, path):
        with open(path, "wb") as f:
            f.write(b"P6 320 240 255\n")
            for row in self.fb:
                for c in row:
                    f.write(bytes(((c >> 11) << 3, ((c >> 5) & 63) << 2,
                                   (c & 31) << 3)))


LCD = FakeLCD()


class FakeSerial:
    def stats(self, e): return "ready_bytes=0 upcoming_bytes=0"


class Cmd:
    _serial = FakeSerial()

    def __init__(self, fmt):
        self.name = fmt.split()[0]

    def send_wait_ack(self, args, **kw):
        self.send(args)

    def send(self, args, **kw):
        if self.name == "tftlcd_cmd":
            LCD.cmd(args[1], args[2])
        elif self.name == "tftlcd_palette":
            LCD.palette(args[1], args[2])
        elif self.name == "tftlcd_fill":
            LCD.fill(args[1], args[2])
        elif self.name == "tftlcd_draw":
            LCD.draw(args[1], args[2], args[3])


class FakeSerial:
    def stats(self, e): return "ready_bytes=0 upcoming_bytes=0"


class FakeMCU:
    _serial = FakeSerial()
    def create_oid(self): return 1
    def add_config_cmd(self, s): pass
    def register_config_callback(self, cb): self.cb = cb
    def lookup_command(self, fmt, cq=None): return Cmd(fmt)
    def register_response(self, cb, name): pass


MCU = FakeMCU()


class FakeSPI:
    def get_mcu(self): return MCU
    def get_oid(self): return 0
    def get_command_queue(self): return None


STATE = {"state": "standby"}


class Obj:
    def __init__(self, st): self.st = st
    def get_status(self, e): return self.st() if callable(self.st) else self.st
    # toolhead: руху нема (print_time < est_print_time, черга порожня)
    def check_busy(self, e): return 0., 1., True


class FakeReactor:
    NOW = 0.
    NEVER = 9e99
    def register_timer(self, cb): return cb
    def update_timer(self, t, w): pass
    def monotonic(self): return 100.
    def register_callback(self, cb): cb(0.)
    def pause(self, t): return t


class FakePrinter:
    def __init__(self):
        self.reactor = FakeReactor()
        self.objs = {
            "extruder": Obj(lambda: {"temperature": 214.6, "target": 215.}
                            if STATE["state"] == "printing"
                            else {"temperature": 24.3, "target": 0.}),
            "heater_bed": Obj(lambda: {"temperature": 59.8, "target": 60.}
                              if STATE["state"] == "printing"
                              else {"temperature": 22.1, "target": 0.}),
            "print_stats": Obj(lambda: {"state": STATE["state"],
                                        "filename": "floorplan_B.gcode",
                                        "print_duration": 4980.,
                                        "total_duration": 5280.,
                                        "filament_used": 9000.,
                                        "info": {"current_layer": 37,
                                                 "total_layer": 140}}),
            "virtual_sdcard": Obj({"progress": 0.43, "file_position": 0,
                                    "file_path": None}),
            "display_status": Obj({"progress": 0., "message": None}),
            "toolhead": Obj({"position": [10, 10, 12.4, 0], "homed_axes": "xyz"}),
            "fan": Obj({"speed": 1.0}),
            "gcode_move": Obj({"homing_origin": [0, 0, -0.02, 0],
                               "speed_factor": 1.0}),
            "pins": None, "gcode": types.SimpleNamespace(
                register_command=lambda *a, **k: None, run_script=print),
        }
    def get_reactor(self): return self.reactor
    def lookup_object(self, n, default=None): return self.objs.get(n, default)
    def register_event_handler(self, *a): pass
    def load_object(self, config, n): return None


class FakeConfig:
    def __init__(self, p): self.p = p
    def get_printer(self): return self.p
    def get_name(self): return "tftlcd"
    def get(self, k, default=None):
        return {"dc_pin": "PB0", "backlight_pin": "PC0"}.get(k, default)
    def getfloat(self, k, default=None, **kw): return default
    def getint(self, k, default=None, **kw): return default
    error = Exception


def load():
    pkg = types.ModuleType("extras"); pkg.__path__ = [os.path.join(ROOT, "klippy")]
    sys.modules["extras"] = pkg
    busmod = types.ModuleType("extras.bus")
    busmod.MCU_SPI_from_config = lambda *a, **k: FakeSPI()
    sys.modules["extras.bus"] = busmod
    for name in ("tftlcd_assets", "tftlcd"):
        spec = importlib.util.spec_from_file_location(
            "extras." + name, os.path.join(ROOT, "klippy", name + ".py"))
        m = importlib.util.module_from_spec(spec)
        sys.modules["extras." + name] = m
        spec.loader.exec_module(m)
    return sys.modules["extras.tftlcd"]


def drain(lcd):
    if lcd.txq and not lcd.tx_running:
        lcd._tx_loop(0.)


def main():
    mod = load()
    p = FakePrinter()
    p.objs["pins"] = types.SimpleNamespace(
        lookup_pin=lambda n: {"pin": n, "chip": MCU})
    lcd = mod.TftLcd(FakeConfig(p))
    MCU.cb()
    lcd._tick(0.); drain(lcd); lcd._tick(0.); drain(lcd)   # init + splash
    LCD.save(os.path.join(OUT, "splash.ppm")); print("splash bytes", LCD.bytes_sent)
    LCD.bytes_sent = 0
    lcd._tick(0.); drain(lcd)
    LCD.save(os.path.join(OUT, "status_idle.ppm")); print("idle frame bytes", LCD.bytes_sent)
    STATE["state"] = "printing"
    LCD.bytes_sent = 0
    lcd._tick(0.); drain(lcd)
    print("print update bytes (after idle)", LCD.bytes_sent)
    LCD.bytes_sent = 0
    lcd._tick(0.); drain(lcd)
    print("print update bytes (nothing changed)", LCD.bytes_sent)
    LCD.save(os.path.join(OUT, "status_print.ppm"))
    LCD.bytes_sent = 0
    lcd._enc_cw(0.); lcd._enc_cw(0.); drain(lcd)
    LCD.save(os.path.join(OUT, "menu.ppm")); print("menu bytes", LCD.bytes_sent)
    import time as _t
    t = _t.perf_counter()
    for _ in range(20):
        lcd.text(0, 0, "floorplan_B.gcode  45%  x", 'S'); lcd.txq.clear()
    print("text S 25 chars: %.2f ms (laptop)" % ((_t.perf_counter() - t) / 20 * 1000))
    missing = sys.modules["extras.tftlcd"].Font.missing
    print("MISSING GLYPHS:", "".join(sorted(missing)) if missing else "none")


main()
