// Kobra Go: потокові команди для SPI TFT (ST7789/ST7796-сумісний) поверх spicmds.
//
// Хост шле компактні дані (заливка, 1/2/4 bpp з палітрою), MCU розгортає їх
// у RGB565 і відправляє на дисплей шматками, щоб не блокувати задачі надовго.
//
// This file may be distributed under the terms of the GNU GPLv3 license.

#include <string.h> // memcpy
#include "basecmd.h" // oid_alloc
#include "board/gpio.h" // gpio_out_write
#include "command.h" // DECL_COMMAND
#include "sched.h" // shutdown
#include "spicmds.h" // spidev_transfer

#define PALETTE_SIZE 16
#define CHUNK 64 // байт SPI за один spidev_transfer

struct tftlcd {
    struct spidev_s *spi;
    struct gpio_out dc;
    uint16_t palette[PALETTE_SIZE];
};

void
command_config_tftlcd(uint32_t *args)
{
    struct tftlcd *t = oid_alloc(args[0], command_config_tftlcd, sizeof(*t));
    t->spi = spidev_oid_lookup(args[1]);
    t->dc = gpio_out_setup(args[2], 1);
    if (args[3])
        // підсвітка: просто вмикаємо
        gpio_out_setup(args[4], 1);
    memset(t->palette, 0, sizeof(t->palette));
    t->palette[1] = 0xffff;
}
DECL_COMMAND(command_config_tftlcd,
             "config_tftlcd oid=%c spi_oid=%c dc_pin=%u has_bl=%c bl_pin=%u");

static struct tftlcd *
tftlcd_lookup(uint8_t oid)
{
    return oid_lookup(oid, command_config_tftlcd);
}

// Команда контролера (DC=0) + її параметри (DC=1)
void
command_tftlcd_cmd(uint32_t *args)
{
    struct tftlcd *t = tftlcd_lookup(args[0]);
    uint8_t cmd = args[1];
    uint8_t len = args[2];
    uint8_t *data = command_decode_ptr(args[3]);
    gpio_out_write(t->dc, 0);
    spidev_transfer(t->spi, 0, 1, &cmd);
    gpio_out_write(t->dc, 1);
    if (len)
        spidev_transfer(t->spi, 0, len, data);
}
DECL_COMMAND(command_tftlcd_cmd, "tftlcd_cmd oid=%c cmd=%c data=%*s");

// Записати кольори в палітру, починаючи з індексу start (big-endian RGB565)
void
command_tftlcd_palette(uint32_t *args)
{
    struct tftlcd *t = tftlcd_lookup(args[0]);
    uint8_t start = args[1];
    uint8_t len = args[2];
    uint8_t *data = command_decode_ptr(args[3]);
    uint8_t i;
    for (i = 0; i + 1 < len; i += 2) {
        uint8_t idx = start + i / 2;
        if (idx >= PALETTE_SIZE)
            break;
        t->palette[idx] = (data[i] << 8) | data[i + 1];
    }
}
DECL_COMMAND(command_tftlcd_palette, "tftlcd_palette oid=%c start=%c data=%*s");

// Залити `count` пікселів одним кольором (після RAMWR, вікно задає хост)
void
command_tftlcd_fill(uint32_t *args)
{
    struct tftlcd *t = tftlcd_lookup(args[0]);
    uint16_t color = args[1];
    uint32_t count = args[2];
    if (count > 4096)
        shutdown("tftlcd_fill count too large");
    uint8_t buf[CHUNK];
    uint8_t hi = color >> 8, lo = color;
    uint8_t i;
    for (i = 0; i < CHUNK; i += 2) {
        buf[i] = hi;
        buf[i + 1] = lo;
    }
    while (count) {
        uint32_t n = count > CHUNK / 2 ? CHUNK / 2 : count;
        spidev_transfer(t->spi, 0, n * 2, buf);
        count -= n;
    }
}
DECL_COMMAND(command_tftlcd_fill, "tftlcd_fill oid=%c color=%hu count=%u");

// Пікселі з палітри: bpp = 1, 2 або 4; старші біти — лівіші пікселі.
// skip — скільки пікселів з кінця останнього байта не виводити.
void
command_tftlcd_draw(uint32_t *args)
{
    struct tftlcd *t = tftlcd_lookup(args[0]);
    uint8_t bpp = args[1];
    uint8_t skip = args[2];
    uint8_t len = args[3];
    uint8_t *data = command_decode_ptr(args[4]);
    if (bpp != 1 && bpp != 2 && bpp != 4)
        shutdown("tftlcd_draw invalid bpp");
    uint8_t per_byte = 8 / bpp, mask = (1 << bpp) - 1;
    uint32_t total = (uint32_t)len * per_byte;
    if (skip < total)
        total -= skip;
    else
        total = 0;
    uint8_t buf[CHUNK];
    uint8_t pos = 0;
    uint32_t px;
    for (px = 0; px < total; px++) {
        uint8_t byte = data[px / per_byte];
        uint8_t shift = 8 - bpp * (1 + px % per_byte);
        uint16_t c = t->palette[(byte >> shift) & mask];
        buf[pos++] = c >> 8;
        buf[pos++] = c;
        if (pos >= CHUNK) {
            spidev_transfer(t->spi, 0, pos, buf);
            pos = 0;
        }
    }
    if (pos)
        spidev_transfer(t->spi, 0, pos, buf);
}
DECL_COMMAND(command_tftlcd_draw,
             "tftlcd_draw oid=%c bpp=%c skip=%c data=%*s");
