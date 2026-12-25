// SPDX-License-Identifier: GPL-3.0-or-later
// Simulated TMC2208/2209 drivers, in place of src/tmcuart.c. Same commands as the
// original, but the datagram is answered here instead of being clocked out on a pin.
#include <string.h>
#include "basecmd.h" // oid_alloc
#include "command.h" // DECL_COMMAND
#include "sched.h" // shutdown

struct tmcuart_s { uint32_t regs[4][128]; uint8_t ifcnt[4]; };

static uint8_t
crc8(uint8_t *d, int len)
{
    uint8_t crc = 0;
    while (len--) {
        uint8_t b = *d++, i;
        for (i = 0; i < 8; i++, b >>= 1)
            crc = ((crc >> 7) ^ (b & 1)) ? (crc << 1) ^ 0x07 : crc << 1;
    }
    return crc;
}

// Serial framing: start bit 0, eight data bits lowest first, stop bit 1
static int
unframe(uint8_t *in, int in_len, uint8_t *out)
{
    int n = in_len * 8 / 10, i, b;
    for (i = 0; i < n; i++)
        for (out[i] = 0, b = 0; b < 8; b++) {
            int pos = i * 10 + 1 + b;
            out[i] |= ((in[pos >> 3] >> (pos & 7)) & 1) << b;
        }
    return n;
}

static void
frame(uint8_t *in, int len, uint8_t *out)
{
    memset(out, 0, len * 10 / 8);
    int i, b;
    for (i = 0; i < len; i++)
        for (b = 1; b < 10; b++) {
            int pos = i * 10 + b;
            if (b == 9 || (in[i] >> (b - 1)) & 1)
                out[pos >> 3] |= 1 << (pos & 7);
        }
}

void
command_config_tmcuart(uint32_t *args)
{
    struct tmcuart_s *t = oid_alloc(args[0], command_config_tmcuart, sizeof(*t));
    int i;
    for (i = 0; i < 4; i++)
        t->regs[i][0x06] = 0x21000000; // IOIN: TMC2209 version
}
DECL_COMMAND(command_config_tmcuart,
             "config_tmcuart oid=%c rx_pin=%u pull_up=%c tx_pin=%u bit_time=%u");

void
command_tmcuart_send(uint32_t *args)
{
    struct tmcuart_s *t = oid_lookup(args[0], command_config_tmcuart);
    uint8_t write_len = args[1], *write = command_decode_ptr(args[2]), read_len = args[3];
    uint8_t msg[8], out[10], len = 0;
    if (write_len > 10 || read_len > 10)
        shutdown("tmcuart data too large");
    int n = unframe(write, write_len, msg);
    uint8_t addr = msg[1] & 3, reg = msg[2] & 0x7f;
    if (n == 8 && msg[2] & 0x80) {
        t->regs[addr][reg] = msg[3] << 24 | msg[4] << 16 | msg[5] << 8 | msg[6];
        if (reg == 0x01) // GSTAT is cleared by writing it
            t->regs[addr][reg] = 0;
        t->ifcnt[addr]++;
    } else if (n == 4 && read_len == 10) {
        uint32_t v = reg == 0x02 ? t->ifcnt[addr] : t->regs[addr][reg];
        uint8_t reply[8] = { 0x05, 0xff, reg, v >> 24, v >> 16, v >> 8, v };
        reply[7] = crc8(reply, 7);
        frame(reply, 8, out);
        len = 10;
    }
    sendf("tmcuart_response oid=%c read=%*s", args[0], len, out);
}
DECL_COMMAND(command_tmcuart_send, "tmcuart_send oid=%c write=%*s read=%c");
