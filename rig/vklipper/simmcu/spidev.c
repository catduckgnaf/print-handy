// SPDX-License-Identifier: GPL-3.0-or-later
// SPI of the simulated MCU, in place of src/linux/spidev.c. Every bus carries one
// TMC2240-style driver: 5 byte datagrams, a read returns the register asked for in
// the datagram before it. Anything else reads zeros.
#include <string.h>
#include "command.h" // DECL_ENUMERATION
#include "gpio.h" // spi_setup

#define BUSES 8
DECL_ENUMERATION("spi_bus", "spi1", 0);
DECL_ENUMERATION("spi_bus", "spi1a", 1);
DECL_ENUMERATION("spi_bus", "spi2", 2);
DECL_ENUMERATION("spi_bus", "spi2a", 3);
DECL_ENUMERATION("spi_bus", "spi3", 4);
DECL_ENUMERATION("spi_bus", "spi3a", 5);
DECL_ENUMERATION("spi_bus", "spi4", 6);

static uint8_t regs[BUSES][128][4], last[BUSES];

struct spi_config
spi_setup(uint32_t bus, uint8_t mode, uint32_t rate)
{
    static const uint8_t version[4] = { 0x40, 0, 0, 0 }, temp[4] = { 0, 0, 0x08, 0xb6 };
    if (bus < BUSES) {
        memcpy(regs[bus][0x04], version, 4);
        memcpy(regs[bus][0x51], temp, 4); // about 25 C
    }
    return (struct spi_config){ .fd = bus, .rate = rate };
}

void spi_prepare(struct spi_config config) { }

void
spi_transfer(struct spi_config config, uint8_t receive_data, uint8_t len, uint8_t *data)
{
    uint8_t bus = config.fd, reg = data[0] & 0x7f, reply[5] = { 0 };
    if (len != 5 || bus >= BUSES) {
        if (receive_data)
            memset(data, 0, len);
        return;
    }
    memcpy(&reply[1], regs[bus][last[bus]], 4);
    if (data[0] & 0x80)
        memcpy(regs[bus][reg], &data[1], 4);
    if (reg == 0x01) // GSTAT is cleared by writing it
        memset(regs[bus][reg], 0, 4);
    last[bus] = reg;
    if (receive_data)
        memcpy(data, reply, 5);
}
