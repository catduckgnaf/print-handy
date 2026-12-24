// SPDX-License-Identifier: GPL-3.0-or-later
// Digital pins and PWM of the simulated MCU, in place of src/linux/gpio.c
#include "command.h" // DECL_ENUMERATION_RANGE
#include "gpio.h" // gpio_out_write
#include "internal.h"
#include "sched.h" // shutdown
#include "simworld.h"

DECL_ENUMERATION_RANGE("pin", "PA0", 0, 16);
DECL_ENUMERATION_RANGE("pin", "PB0", 16, 16);
DECL_ENUMERATION_RANGE("pin", "PC0", 32, 16);
DECL_ENUMERATION_RANGE("pin", "PD0", 48, 16);
DECL_ENUMERATION_RANGE("pin", "PE0", 64, 16);
DECL_ENUMERATION_RANGE("pin", "PF0", 80, 16);
DECL_ENUMERATION_RANGE("pin", "PG0", 96, 16);
DECL_ENUMERATION_RANGE("pin", "PH0", 112, 16);
DECL_ENUMERATION_RANGE("pin", "PI0", 128, 16);
DECL_ENUMERATION("pin", "ADC_TEMPERATURE", SIM_PINS);

struct gpio_line { uint32_t pin; uint8_t state, idle; };
static struct gpio_line lines[SIM_PINS];

static struct gpio_line *
get_line(uint32_t pin)
{
    if (pin >= SIM_PINS)
        shutdown("Not a valid pin");
    lines[pin].pin = pin;
    return &lines[pin];
}

void
gpio_out_write(struct gpio_out g, uint8_t val)
{
    g.line->state = !!val;
    sim_out(g.line->pin, val);
}

void
gpio_out_reset(struct gpio_out g, uint8_t val)
{
    gpio_out_write(g, val);
}

struct gpio_out
gpio_out_setup(uint32_t pin, uint8_t val)
{
    struct gpio_out g = { .line = get_line(pin) };
    gpio_out_write(g, val);
    return g;
}

void
gpio_out_toggle_noirq(struct gpio_out g)
{
    gpio_out_write(g, !g.line->state);
}

void
gpio_out_toggle(struct gpio_out g)
{
    gpio_out_write(g, !g.line->state);
}

void
gpio_in_reset(struct gpio_in g, int8_t pull_up)
{
    g.line->idle = pull_up > 0;
}

struct gpio_in
gpio_in_setup(uint32_t pin, int8_t pull_up)
{
    struct gpio_in g = { .line = get_line(pin) };
    gpio_in_reset(g, pull_up);
    return g;
}

uint8_t
gpio_in_read(struct gpio_in g)
{
    return sim_in(g.line->pin, g.line->idle);
}
