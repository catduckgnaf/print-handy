// SPDX-License-Identifier: GPL-3.0-or-later
// Pretend printer behind the simulated MCU pins. See ../README.md.
//
// These files are compiled into Klipper's Linux-process MCU (GPL-3.0), in place of
// the files of the same name under src/ and src/linux/.
#ifndef __SIMWORLD_H
#define __SIMWORLD_H

#include <stdint.h>

// Pins PA0..PI15, the STM32 names the real boards use
#define SIM_PORTS 9
#define SIM_PINS (SIM_PORTS * 16)

double sim_speed(void);           // SIM_SPEED: simulated seconds per real second
double sim_now(void);             // simulated seconds, shared by all MCU processes
void sim_out(uint32_t pin, int val);       // a pin was driven
void sim_pwm(uint32_t pin, double duty);   // a hardware PWM pin was set
int sim_in(uint32_t pin, int idle);        // read a digital input
int sim_adc(uint32_t pin);                 // read an analog input, 0..4095
double sim_axis(char axis);                // position of x, y or z in mm

#endif
