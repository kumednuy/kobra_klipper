// HC32F460: апаратний SPI2 для дисплея Kobra Go.
//
// Повторює конфігурацію прошивки Anycubic (board/bsp_spi_tft.cpp):
// SPI2, SCK=PC5, MOSI=PC4, апаратний CS = NSS0 на PB1, 4-провідний режим.
// (У 3-провідному режимі HC32 дозволяє лише CPHA=1, а дисплею потрібен mode 0.)
// Тому на хості шина налаштовується БЕЗ cs_pin (config_spi_without_cs).
//
// Частоту SPI рахуємо з реального PCLK1: тактування за Klipper налаштовує
// бутлоадер, дільник читаємо з CMU_SCFGR.
//
// This file may be distributed under the terms of the GNU GPLv3 license.

#include "board/gpio.h" // spi_setup
#include "command.h" // DECL_ENUMERATION
#include "sched.h" // sched_shutdown
#include "system_hc32f460.h" // SystemCoreClock
#include "hc32f460_gpio.h"
#include "hc32f460_pwc.h"
#include "hc32f460_spi.h"

DECL_ENUMERATION("spi_bus", "spi2_PC5_PC4_PB1", 0);
DECL_CONSTANT_STR("BUS_PINS_spi2_PC5_PC4_PB1", "PC5,PC4,PB1");

// Діагностика: знімок регістрів SPI2 → хост (tftlcd.py пише в klippy.log)
static void
spi2_report(uint8_t stage)
{
    sendf("spi2_regs stage=%c sr=%u cr1=%u cfg1=%u cfg2=%u fcg1=%u scfgr=%u"
          " pfsr_c5=%u", stage, M4_SPI2->SR, M4_SPI2->CR1, M4_SPI2->CFG1,
          M4_SPI2->CFG2, M4_MSTP->FCG1, M4_SYSREG->CMU_SCFGR,
          *(volatile uint16_t *)&M4_PORT->PFSRC5);
}

#define SPI_WAIT(cond, stage, msg) do {                 \
        uint32_t _n = 2000000;                          \
        while (!(cond))                                 \
            if (!--_n) {                                \
                spi2_report(stage);                     \
                shutdown(msg);                          \
            }                                           \
    } while (0)

static const en_spi_clk_div_t divs[] = {
    SpiClkDiv2, SpiClkDiv4, SpiClkDiv8, SpiClkDiv16,
    SpiClkDiv32, SpiClkDiv64, SpiClkDiv128, SpiClkDiv256,
};

struct spi_config
spi_setup(uint32_t bus, uint8_t mode, uint32_t rate)
{
    if (bus != 0 || mode > 3)
        shutdown("Invalid spi config");

    SystemCoreClockUpdate();
    uint32_t pclk1 = SystemCoreClock >> M4_SYSREG->CMU_SCFGR_f.PCLK1S;
    uint32_t i = 0;
    while (i < 7 && (pclk1 >> (i + 1)) > rate)
        i++;

    PWC_Fcg1PeriphClockCmd(PWC_FCG1_PERIPH_SPI2, Enable);
    PORT_SetFunc(PortC, Pin05, Func_Spi2_Sck, Disable);
    PORT_SetFunc(PortC, Pin04, Func_Spi2_Mosi, Disable);
    PORT_SetFunc(PortB, Pin01, Func_Spi2_Nss0, Disable);

    stc_spi_init_t s;
    MEM_ZERO_STRUCT(s);
    s.enClkDiv = divs[i];
    s.enFrameNumber = SpiFrameNumber1;
    s.enDataLength = SpiDataLengthBit8;
    s.enFirstBitPosition = SpiFirstBitPositionMSB;
    s.enSckPolarity = (mode & 2) ? SpiSckIdleLevelHigh : SpiSckIdleLevelLow;
    s.enSckPhase = (mode & 1) ? SpiSckOddChangeEvenSample
                              : SpiSckOddSampleEvenChange;
    s.enReadBufferObject = SpiReadReceiverBuffer;
    s.enWorkMode = SpiWorkMode4Line;
    // лише передача: дисплею зворотний канал не потрібен, а в повному дуплексі
    // буфер прийому виявився повним ще до першого байта → OVRERF зупиняв SPI
    // (діагностика 0.2: SR 0xA0 після налаштування, 0x21 на першому байті)
    s.enTransMode = SpiTransOnlySend;
    s.enCommAutoSuspendEn = Disable;
    s.enModeFaultErrorDetectEn = Disable;
    s.enParitySelfDetectEn = Disable;
    s.enParityEn = Disable;
    s.enParity = SpiParityEven;
    s.enMasterSlaveMode = SpiModeMaster;
    s.stcDelayConfig.enSsSetupDelayOption = SpiSsSetupDelayCustomValue;
    s.stcDelayConfig.enSsSetupDelayTime = SpiSsSetupDelaySck1;
    s.stcDelayConfig.enSsHoldDelayOption = SpiSsHoldDelayCustomValue;
    s.stcDelayConfig.enSsHoldDelayTime = SpiSsHoldDelaySck1;
    s.stcDelayConfig.enSsIntervalTimeOption = SpiSsIntervalCustomValue;
    s.stcDelayConfig.enSsIntervalTime = SpiSsIntervalSck1PlusPck2;
    s.stcSsConfig.enSsValidBit = SpiSsValidChannel0;
    s.stcSsConfig.enSs0Polarity = SpiSsLowValid;
    SPI_Cmd(M4_SPI2, Disable);
    SPI_Init(M4_SPI2, &s);
    SPI_Cmd(M4_SPI2, Disable);
    (void)M4_SPI2->DR;
    SPI_ClearFlag(M4_SPI2, SpiFlagReceiveBufferFull);
    SPI_ClearFlag(M4_SPI2, SpiFlagOverloadError);
    SPI_ClearFlag(M4_SPI2, SpiFlagModeFaultError);
    SPI_ClearFlag(M4_SPI2, SpiFlagUnderloadError);
    SPI_Cmd(M4_SPI2, Enable);
    spi2_report(0);

    return (struct spi_config){ .spi = M4_SPI2, .spi_cr1 = i };
}

void
spi_prepare(struct spi_config config)
{
}

void
spi_transfer(struct spi_config config, uint8_t receive_data
             , uint8_t len, uint8_t *data)
{
    M4_SPI_TypeDef *spi = config.spi;
    // режим «лише передача»: прийом не підтримується (дисплею не потрібен)
    if (receive_data)
        shutdown("spi2: receive not supported (send-only bus)");
    while (len--) {
        SPI_WAIT(spi->SR_f.TDEF, 1, "spi2: TX buffer never empty");
        spi->DR = *data++;
    }
    if (spi->SR_f.OVRERF || spi->SR_f.MODFERF || spi->SR_f.UDRERF) {
        spi2_report(4);
        shutdown("spi2: error flag set");
    }
    // дочекатись, поки останній байт піде з буфера І зсувного регістра —
    // інакше DC перемкнеться посеред байта команди
    SPI_WAIT(spi->SR_f.TDEF, 1, "spi2: TX buffer never empty");
    SPI_WAIT(!spi->SR_f.IDLNF, 3, "spi2: never idle");
}
