// SPDX-License-Identifier: GPL-3.0-or-later
// Pretend printer behind the simulated MCU pins: steppers move axes, axes press
// endstops, heater pins warm sensors. One world is shared by all the MCU processes
// of a printer through a shared memory file, because a stepper and its endstop can
// sit on different boards (the AD5X X endstop does).
//
// Environment:
//   SIM_MCU    name of this board as in [mcu <name>], "mcu" for the main one
//   SIM_WORLD  world file (format below)
//   SIM_SHM    shared memory file, default /dev/shm/simworld
//   SIM_SPEED  simulated seconds per real second, default 1
//
// World file, one item per line, '#' starts a comment. Pins are <mcu>:[!]P<port><n>:
//   stepper <name> <step pin> <dir pin> <steps per mm> <start mm>
//   kinematics corexy <a> <b> <z>       (or: kinematics cartesian <x> <y> <z>)
//   switch <pin> <axis> <min> <max>     input is active while the axis is in range
//   stall <pin> <stepper>             corexy motor <a> or <b> pushing the carriage into x 0 or y 0
//   level <pin> <0|1>                   fixed digital input
//   analog <pin> <0..4095>              fixed analog input
//   shared <pin> <slot 0..7> <0..4095>  analog input another program can change: a 32 bit
//                                       integer at byte 4 + 4 * slot of the shared file
//   heater <heater pin> <sensor pin> <deg/s at full power> <cooling time constant s>
//   dock <park pin> <active pin> <valid pin> <x> <y> <slide mm>   see tool_update()
#include <fcntl.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include "command.h" // DECL_CONSTANT
#include "sched.h" // DECL_INIT
#include "simworld.h"

#define MAX_STEPPERS 16
#define MAX_RULES 128
#define MAX_DOCKS 8
#define NOPIN 0xffff
#define AMBIENT 25.
#define ADC_FULL 4095

enum { R_SWITCH, R_LEVEL, R_ANALOG, R_HEATER, R_STALL, R_SHARED };

struct rule {
    int kind;
    uint32_t pin, heater;
    int invert, axis;
    double a, b;
};
struct stepper_def { char name[16]; uint32_t step, dir; int dir_invert, mine; double per_mm; };
struct dock_def { uint32_t park, active, valid; int park_mine, tool_mine; double x, y, dx; };

struct shared {
    uint32_t magic;
    volatile int32_t shared[8]; // keep right after magic, see "shared" above
    volatile double steps[MAX_STEPPERS];
    volatile double temp[SIM_PINS * 8];
    volatile int held;          // dock number of the tool on the carriage, -1 for none
};

static struct shared *shm;
static struct rule rules[MAX_RULES];
static struct stepper_def steppers[MAX_STEPPERS];
static struct dock_def docks[MAX_DOCKS];
static int nrules, nsteppers, ndocks, corexy, kin[3] = {-1, -1, -1};
static int8_t step_of[SIM_PINS], dir_of[SIM_PINS], rule_of[SIM_PINS], heat_of[SIM_PINS];
static uint8_t level[SIM_PINS];
static struct { double on_since, on_time, last, duty; int hw; } heat[SIM_PINS];
static char mcu_name[16] = "mcu";
static double speed = 1.;

double sim_speed(void) { return speed; }

double
sim_now(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (ts.tv_sec + ts.tv_nsec * 1e-9) * speed;
}

// Parse "<mcu>:[!]PA0". Returns 1 when the pin is on this board.
static int
parse_pin(const char *s, uint32_t *pin, int *invert)
{
    const char *c = strchr(s, ':');
    int mine = c && strlen(mcu_name) == (size_t)(c - s) && !strncmp(s, mcu_name, c - s);
    c = c ? c + 1 : s;
    int inv = *c == '!';
    c += inv;
    if (invert)
        *invert = inv;
    *pin = NOPIN;
    if (c[0] == 'P' && c[1] >= 'A' && c[1] < 'A' + SIM_PORTS)
        *pin = (c[1] - 'A') * 16 + atoi(c + 2);
    return mine && *pin < SIM_PINS;
}

static int
stepper_index(const char *name)
{
    int i;
    for (i = 0; i < nsteppers; i++)
        if (!strcmp(steppers[i].name, name))
            return i;
    fprintf(stderr, "simworld: unknown stepper %s\n", name);
    exit(1);
}

static void
add_rule(struct rule r, int mine)
{
    if (!mine || nrules >= MAX_RULES)
        return;
    rule_of[r.pin] = nrules;
    rules[nrules++] = r;
}

static void
load_line(char *line, int fresh)
{
    char w[8][48];
    char *hash = strchr(line, '#');
    if (hash)
        *hash = 0;
    int n = sscanf(line, "%47s %47s %47s %47s %47s %47s %47s %47s"
                   , w[0], w[1], w[2], w[3], w[4], w[5], w[6], w[7]);
    if (n < 1)
        return;
    struct rule r;
    memset(&r, 0, sizeof(r));
    if (!strcmp(w[0], "stepper") && n == 6 && nsteppers < MAX_STEPPERS) {
        struct stepper_def *s = &steppers[nsteppers];
        snprintf(s->name, sizeof(s->name), "%.15s", w[1]);
        s->mine = parse_pin(w[2], &s->step, NULL);
        parse_pin(w[3], &s->dir, &s->dir_invert);
        s->per_mm = atof(w[4]);
        if (s->mine) {
            step_of[s->step] = nsteppers;
            dir_of[s->dir] = nsteppers;
        }
        if (fresh)
            shm->steps[nsteppers] = atof(w[5]) * s->per_mm;
        nsteppers++;
    } else if (!strcmp(w[0], "kinematics") && n == 5) {
        corexy = !strcmp(w[1], "corexy");
        int i;
        for (i = 0; i < 3; i++)
            kin[i] = stepper_index(w[2 + i]);
    } else if (!strcmp(w[0], "switch") && n == 5) {
        r.kind = R_SWITCH;
        r.axis = w[2][0];
        r.a = atof(w[3]);
        r.b = atof(w[4]);
        int mine = parse_pin(w[1], &r.pin, &r.invert);
        add_rule(r, mine);
    } else if ((!strcmp(w[0], "level") || !strcmp(w[0], "analog")) && n == 3) {
        r.kind = w[0][0] == 'l' ? R_LEVEL : R_ANALOG;
        r.a = atof(w[2]);
        int mine = parse_pin(w[1], &r.pin, &r.invert);
        add_rule(r, mine);
    } else if (!strcmp(w[0], "shared") && n == 4) {
        r.kind = R_SHARED;
        r.axis = atoi(w[2]) & 7;
        int mine = parse_pin(w[1], &r.pin, &r.invert);
        add_rule(r, mine);
        if (fresh)
            shm->shared[r.axis] = atoi(w[3]);
    } else if (!strcmp(w[0], "heater") && n == 5) {
        r.kind = R_HEATER;
        r.a = atof(w[3]);
        r.b = atof(w[4]);
        int mine = parse_pin(w[2], &r.pin, NULL);
        parse_pin(w[1], &r.heater, NULL);
        if (mine)
            heat_of[r.heater] = nrules;
        add_rule(r, mine);
    } else if (!strcmp(w[0], "stall") && n == 3) {
        r.kind = R_STALL;
        r.axis = stepper_index(w[2]);
        int mine = parse_pin(w[1], &r.pin, &r.invert);
        add_rule(r, mine);
    } else if (!strcmp(w[0], "dock") && n == 7 && ndocks < MAX_DOCKS) {
        struct dock_def *d = &docks[ndocks++];
        d->park_mine = parse_pin(w[1], &d->park, NULL);
        d->tool_mine = parse_pin(w[2], &d->active, NULL);
        parse_pin(w[3], &d->valid, NULL);
        d->x = atof(w[4]);
        d->y = atof(w[5]);
        d->dx = atof(w[6]);
    } else {
        fprintf(stderr, "simworld: cannot read line: %s\n", line);
        exit(1);
    }
}

void
simworld_init(void)
{
    char *e = getenv("SIM_MCU");
    if (e)
        snprintf(mcu_name, sizeof(mcu_name), "%s", e);
    if ((e = getenv("SIM_SPEED")) && atof(e) > 0.)
        speed = atof(e);
    memset(step_of, -1, sizeof(step_of));
    memset(dir_of, -1, sizeof(dir_of));
    memset(rule_of, -1, sizeof(rule_of));
    memset(heat_of, -1, sizeof(heat_of));

    e = getenv("SIM_SHM");
    int fd = open(e ? e : "/dev/shm/simworld", O_RDWR | O_CREAT, 0666);
    if (fd < 0 || ftruncate(fd, sizeof(*shm))) {
        perror("simworld shared memory");
        exit(1);
    }
    shm = mmap(NULL, sizeof(*shm), PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    // The first process to see an unmarked file fills it in. Restarts of an MCU
    // (config_reset re-executes this program) keep the positions and temperatures.
    int i, fresh = !__sync_val_compare_and_swap(&shm->magic, 0, 0x51574d31);
    if (fresh) {
        for (i = 0; i < SIM_PINS * 8; i++)
            shm->temp[i] = AMBIENT;
        shm->held = -1;
    }
    char line[256];
    FILE *f = (e = getenv("SIM_WORLD")) ? fopen(e, "r") : NULL;
    while (f && fgets(line, sizeof(line), f))
        load_line(line, fresh);
    if (f)
        fclose(f);
}
DECL_INIT(simworld_init);

static double
mm(int s)
{
    return s < 0 ? 0. : shm->steps[s] / steppers[s].per_mm;
}

double
sim_axis(char axis)
{
    if (axis == 'z')
        return mm(kin[2]);
    double a = mm(kin[0]), b = mm(kin[1]);
    if (!corexy)
        return axis == 'x' ? a : b;
    return axis == 'x' ? .5 * (a + b) : .5 * (a - b);
}

// Toolchanger docks, the U1 way: with the carriage at the dock's y, sliding sideways
// away from its x picks the tool up, and sliding back to its x leaves it there.
static void
tool_update(void)
{
    double x = sim_axis('x'), y = sim_axis('y');
    int i;
    for (i = 0; i < ndocks; i++) {
        double off = fabs(x - docks[i].x);
        if (fabs(y - docks[i].y) > 1. || off > 2. * docks[i].dx)
            continue;
        if (shm->held < 0 && off > docks[i].dx)
            shm->held = i;
        else if (shm->held == i && off < .3)
            shm->held = -1;
    }
}

void
sim_out(uint32_t pin, int val)
{
    val = !!val;
    if (pin >= SIM_PINS || level[pin] == val)
        return;
    level[pin] = val;
    int s = step_of[pin];
    if (s >= 0 && val) {
        shm->steps[s] += (level[steppers[s].dir] ^ steppers[s].dir_invert) ? 1. : -1.;
        if (ndocks && !((long)shm->steps[s] & 15))
            tool_update();
        return;
    }
    if (heat_of[pin] >= 0) {
        double now = sim_now();
        if (val)
            heat[pin].on_since = now;
        else
            heat[pin].on_time += now - heat[pin].on_since;
    }
}

void
sim_pwm(uint32_t pin, double duty)
{
    if (pin < SIM_PINS) {
        heat[pin].hw = 1;
        heat[pin].duty = duty;
    }
}

// Raw reading of the 100K, beta 3950 thermistor with a 4.7K pullup all three printers use
static int
thermistor(double t)
{
    double r = 100000. * exp(3950. * (1. / (t + 273.15) - 1. / 298.15));
    return ADC_FULL * r / (r + 4700.) + .5;
}

static double
heater_temp(struct rule *r)
{
    volatile double *t = &shm->temp[r->pin];
    double now = sim_now(), dt = now - heat[r->heater].last, on;
    // Boards share pin names, so keep each board's sensors apart
    int slot = 0;
    const char *c;
    for (c = mcu_name; *c; c++)
        slot = (slot * 31 + *c) & 7;
    t = &shm->temp[slot * SIM_PINS + r->pin];
    if (!heat[r->heater].last || dt > 60.) {
        heat[r->heater].last = now;
        heat[r->heater].on_time = 0.;
        heat[r->heater].on_since = now;
        return *t;
    }
    if (dt < .001)
        return *t;
    if (heat[r->heater].hw) {
        on = heat[r->heater].duty;
    } else {
        on = heat[r->heater].on_time;
        if (level[r->heater]) {
            on += now - heat[r->heater].on_since;
            heat[r->heater].on_since = now;
        }
        heat[r->heater].on_time = 0.;
        on /= dt;
    }
    heat[r->heater].last = now;
    *t += (r->a * on - (*t - AMBIENT) / r->b) * dt;
    return *t;
}

static int
stalled(int s)
{
    int forward = level[steppers[s].dir] ^ steppers[s].dir_invert;
    int y_forward = s == kin[0] ? forward : !forward;
    return (!forward && sim_axis('x') <= 0.) || (!y_forward && sim_axis('y') <= 0.);
}

int
sim_in(uint32_t pin, int idle)
{
    if (pin >= SIM_PINS || rule_of[pin] < 0)
        return idle;
    struct rule *r = &rules[rule_of[pin]];
    int v = 0;
    if (r->kind == R_SWITCH) {
        double p = sim_axis(r->axis);
        v = p >= r->a && p <= r->b;
    } else if (r->kind == R_STALL) {
        v = stalled(r->axis);
    } else {
        return !!r->a;
    }
    return v ^ r->invert;
}

int
sim_adc(uint32_t pin)
{
    if (pin >= SIM_PINS)
        return thermistor(AMBIENT);
    int i;
    for (i = 0; i < ndocks; i++) {
        struct dock_def *d = &docks[i];
        if (d->park_mine && pin == d->park) {
            return shm->held == i ? ADC_FULL - 5 : 0;
        }
        if (d->tool_mine && (pin == d->active || pin == d->valid))
            return shm->held == i ? 0 : ADC_FULL - 5;
    }
    if (rule_of[pin] < 0)
        return thermistor(AMBIENT);
    struct rule *r = &rules[rule_of[pin]];
    if (r->kind == R_HEATER)
        return thermistor(heater_temp(r));
    if (r->kind == R_SHARED)
        return shm->shared[r->axis];
    return r->a;
}
