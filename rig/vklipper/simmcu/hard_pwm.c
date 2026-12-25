// SPDX-License-Identifier: GPL-3.0-or-later
// Hardware PWM of the simulated MCU, in place of src/linux/hard_pwm.c
#include "command.h" // DECL_CONSTANT
#include "gpio.h" // gpio_pwm_write
#include "simworld.h"

DECL_CONSTANT("PWM_MAX", 255);

struct gpio_pwm
gpio_pwm_setup(uint32_t pin, uint32_t cycle_time, uint16_t val)
{
    struct gpio_pwm g = { .duty_fd = pin, .period = cycle_time };
    gpio_pwm_write(g, val);
    return g;
}

void
gpio_pwm_write(struct gpio_pwm g, uint16_t val)
{
    sim_pwm(g.duty_fd, val / 255.);
}
