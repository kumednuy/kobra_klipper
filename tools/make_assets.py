#!/usr/bin/env python3
"""Генерує шрифти (2 bpp, моноширинні) і заставку (4 bpp, 16 кольорів) для tftlcd.

Рендерить через ImageMagick на хості (flatpak-spawn --host magick), без PIL.
Результат: klippy/tftlcd_assets.py (дані в base64+zlib).
"""
import base64, os, subprocess, sys, zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT = os.path.join(ROOT, "klippy", "tftlcd_assets.py")
TMP = os.environ.get("TMPDIR_ASSETS", "/tmp")

FONT = "/usr/share/fonts/adobe-source-code-pro-fonts/SourceCodePro-Bold.otf"
FONT_TITLE = "/usr/share/fonts/abattis-cantarell-fonts/Cantarell-ExtraBold.otf"
FONT_SUB = "/usr/share/fonts/abattis-cantarell-fonts/Cantarell-Bold.otf"

ASCII = "".join(chr(c) for c in range(32, 127))
CYR = "АБВГҐДЕЄЖЗИІЇЙКЛМНОПРСТУФХЦЧШЩЬЮЯабвгґдеєжзиіїйклмнопрстуфхцчшщьюя’"
EXTRA = "°•…▶◀▲▼✓×—–«»№"
FULL = ASCII + CYR + EXTRA
DIGITS = "0123456789°/-.:% ?"

W, H = 320, 240


def magick(args, out_ext="gray"):
    cmd = ["flatpak-spawn", "--host", "magick"] + args
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode:
        sys.exit("magick failed: %s\n%s" % (" ".join(args), res.stderr.decode()))
    return res.stdout


def render_line(text, pointsize, font):
    """Повертає (ширина, висота, байти 8-бітного gray) для рядка тексту."""
    path = os.path.join(TMP, "tftlcd_label.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    geo = magick(["-background", "black", "-fill", "white", "-font", font,
                  "-pointsize", str(pointsize), "label:@" + path,
                  "-format", "%w %h", "info:"]).decode().split()
    w, h = int(geo[0]), int(geo[1])
    raw = magick(["-background", "black", "-fill", "white", "-font", font,
                  "-pointsize", str(pointsize), "label:@" + path,
                  "-depth", "8", "gray:-"])
    assert len(raw) == w * h, (len(raw), w, h)
    return w, h, raw


def make_font(name, chars, pointsize):
    # Моноширинний: рендеримо кожен символ окремо (стабільна сітка),
    # ширину клітинки беремо з рядка-еталону.
    cw_total, ch, _ = render_line("M" * 10, pointsize, FONT)
    cw_real = round(cw_total / 10)
    # ширина клітинки кратна 4 пікселям: при 2 bpp рядок гліфа = цілі байти,
    # тож хост склеює текст із заздалегідь запакованих рядків (без циклу по пікселях)
    cw = (cw_real + 3) // 4 * 4
    glyphs = {}
    for c in chars:
        w, h, raw = render_line(c if c != " " else " ", pointsize, FONT)
        cell = bytearray(cw * ch)
        for y in range(min(h, ch)):
            for x in range(min(w, cw_real)):
                cell[y * cw + x] = raw[y * w + x]
        # 2 bpp: 0..3
        q = bytes(min(3, (v * 4) // 256) for v in cell)
        glyphs[c] = q
    # Обрізаємо порожні рядки зверху/знизу, спільні для всіх гліфів
    def row_empty(r):
        return all(all(g[r * cw + x] == 0 for x in range(cw)) for g in glyphs.values())
    top = 0
    while top < ch - 1 and row_empty(top):
        top += 1
    bot = ch
    while bot > top + 1 and row_empty(bot - 1):
        bot -= 1
    top = max(0, top - 1)
    bot = min(ch, bot + 1)
    nh = bot - top
    packed = {}
    for c, g in glyphs.items():
        packed[c] = bytes(g[top * cw:bot * cw])
    order = "".join(packed.keys())
    blob = b"".join(packed[c] for c in order)
    print("font %s: %d glyphs, cell %dx%d" % (name, len(order), cw, nh))
    return {"w": cw, "h": nh, "chars": order, "data": blob}


def rgb565(r, g, b):
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


def make_splash():
    png = os.path.join(TMP, "tftlcd_splash.png")
    # Фон: темний радіальний градієнт; «шари друку» знизу; назва з градієнтом.
    args = [
        "-size", "%dx%d" % (W, H), "radial-gradient:#1b2a44-#05070c",
        # шари друку — помаранчеві смуги, що звужуються вгору (піраміда)
    ]
    for i in range(7):
        y0 = 214 - i * 9
        half = 120 - i * 14
        shade = ["#ff7a18", "#ff8c2a", "#ff9d3c", "#ffad4e", "#ffbd60", "#ffcc72", "#ffd984"][i]
        args += ["-fill", shade, "-draw",
                 "roundrectangle %d,%d %d,%d 3,3" % (160 - half, y0, 160 + half, y0 + 6)]
    # сопло над пірамідою
    args += ["-fill", "#c9d1dc", "-draw", "rectangle 146,118 174,140",
             "-fill", "#9aa5b4", "-draw", "polygon 150,140 170,140 163,152 157,152",
             "-fill", "#ff7a18", "-draw", "circle 160,156 160,158",
             "-fill", "#5b6778", "-draw", "rectangle 140,110 180,118"]
    # заголовок
    args += ["-font", FONT_TITLE, "-pointsize", "46", "-gravity", "North",
             "-fill", "#000000", "-annotate", "+2+22", "KOBRA GO",
             "-fill", "#ffffff", "-annotate", "+0+20", "KOBRA GO",
             "-font", FONT_SUB, "-pointsize", "18", "-fill", "#ff9d3c",
             "-annotate", "+0+78", "Klipper  •  швидко й рівно"]
    args += [png]
    magick(args)
    # 16 кольорів з дизерингом, без прозорості
    raw = magick([png, "-alpha", "off", "-dither", "FloydSteinberg",
                  "-colors", "16", "-depth", "8", "rgb:-"])
    assert len(raw) == W * H * 3
    # HDRI може дати близнюків після округлення до 8 біт: беремо 16 найчастіших,
    # решту відображаємо в найближчий з них.
    counts = {}
    for i in range(W * H):
        c = raw[i * 3:i * 3 + 3]
        counts[c] = counts.get(c, 0) + 1
    top = sorted(counts, key=counts.get, reverse=True)[:16]
    lut = {}
    for c in counts:
        lut[c] = min(range(len(top)), key=lambda k: sum((a - b) ** 2 for a, b in zip(c, top[k])))
    palette = [rgb565(*c) for c in top]
    idx = bytearray(lut[raw[i * 3:i * 3 + 3]] for i in range(W * H))
    print("splash: %d raw colors -> %d" % (len(counts), len(top)))
    # прев'ю того, що реально буде на екрані
    prev = bytearray()
    for k in idx:
        prev += top[k]
    with open(os.path.join(TMP, "tftlcd_splash_preview.rgb"), "wb") as f:
        f.write(prev)
    packed = bytes((idx[i] << 4) | idx[i + 1] for i in range(0, W * H, 2))
    print("splash: %d colors, %d bytes" % (len(palette), len(packed)))
    return {"palette": palette, "data": packed}


def enc(b):
    return base64.b64encode(zlib.compress(b, 9)).decode()


def main():
    fonts = {
        "S": make_font("S", FULL, 20),
        "M": make_font("M", FULL, 26),
        "L": make_font("L", DIGITS, 52),
    }
    splash = make_splash()
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("# Згенеровано tools/make_assets.py — не редагувати вручну.\n")
        f.write("# Шрифт: Source Code Pro Bold, заставка: Cantarell (обидва SIL OFL).\n")
        f.write("FONTS = {\n")
        for k, ft in fonts.items():
            f.write("    %r: {'w': %d, 'h': %d, 'chars': %r,\n         'data': %r},\n"
                    % (k, ft["w"], ft["h"], ft["chars"], enc(ft["data"])))
        f.write("}\n")
        f.write("SPLASH = {'w': %d, 'h': %d, 'palette': %r,\n          'data': %r}\n"
                % (W, H, splash["palette"], enc(splash["data"])))
    # Прев'ю заставки для перевірки
    print("written", OUT)


if __name__ == "__main__":
    main()
