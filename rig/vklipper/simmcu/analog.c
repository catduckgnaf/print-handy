// SPDX-License-Identifier: GPL-3.0-or-later
// Analog pins of the simulated MCU, in place of src/linux/analog.c
#include "command.h" // DECL_CONSTANT
#include "gpio.h" // gpio_adc_setup
#include "simworld.h"

DECL_CONSTANT("ADC_MAX", 4095);

struct gpio_adc gpio_adc_setup(uint32_t pin) { return (struct gpio_adc){ .fd = pin }; }
uint32_t gpio_adc_sample(struct gpio_adc g) { return 0; }
uint16_t gpio_adc_read(struct gpio_adc g) { return sim_adc(g.fd); }
void gpio_adc_cancel_sample(struct gpio_adc g) { }
