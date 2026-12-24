// SPDX-License-Identifier: GPL-3.0-or-later
// Commands only Snapmaker's U1 boards have. The nozzle coil is a plain switch in the
// world file (its pin is read like any endstop), so these accept the setup and report
// a healthy coil. Power loss detection never triggers. Command strings are the ones
// klippy checks against the MCU dictionary.
#include "basecmd.h" // oid_alloc
#include "board/misc.h" // timer_read_time
#include "command.h" // DECL_COMMAND
#include "sensor_bulk.h" // sensor_bulk_status

#define COIL_HZ 1400000 // inside every coil's min_freq..max_freq

struct coil { struct sensor_bulk sb; };

void
command_inductance_coil_config(uint32_t *args)
{
    struct coil *c = oid_alloc(args[0], command_inductance_coil_config, sizeof(*c));
    sensor_bulk_reset(&c->sb);
}
DECL_COMMAND(command_inductance_coil_config,
             "inductance_coil_config oid=%c cal_mode=%u capture_over_cnt=%u freq_cal_cycle=%u"
             " cal_time_out=%u trigger_mode=%u trigger_invert=%u trg_freq_ht=%u trg_freq_lt=%u"
             " cal_window_size=%u");

void command_virtual_gpio_trigger(uint32_t *args) { }
DECL_COMMAND(command_virtual_gpio_trigger,
             "virtual_gpio_trigger oid=%c absolute_mode=%u trigger_mode=%u trigger_invert=%u"
             " trg_freq_ht=%u trg_freq_lt=%u force_update=%u");

void command_virtual_gpio_trigger_with_timer(uint32_t *args) { }
DECL_COMMAND(command_virtual_gpio_trigger_with_timer,
             "virtual_gpio_trigger_with_timer oid=%c absolute_mode=%u trigger_mode=%u"
             " trigger_invert=%u trg_freq_ht=%u trg_freq_lt=%u force_update=%u clock=%u");

void command_query_inductance_coil(uint32_t *args) { }
DECL_COMMAND(command_query_inductance_coil, "query_inductance_coil oid=%c rest_ticks=%u");

void
command_query_inductance_coil_status(uint32_t *args)
{
    struct coil *c = oid_lookup(args[0], command_inductance_coil_config);
    sensor_bulk_status(&c->sb, args[0], timer_read_time(), 0, 0);
}
DECL_COMMAND(command_query_inductance_coil_status, "query_inductance_coil_status oid=%c");

void
command_query_inductance_coil_config_info(uint32_t *args)
{
    sendf("inductance_coil_info oid=%c cal_mode=%u capture_over_cnt=%u freq_cal_cycle=%u"
          " cal_time_out=%u trigger_mode=%u trigger_invert=%u trg_freq_ht=%u trg_freq_lt=%u"
          " capture_freq=%u virtual_gpio=%u", args[0], 1, 200, 1000, 2000000, 0, 0, 0, 0, COIL_HZ, 0);
}
DECL_COMMAND(command_query_inductance_coil_config_info, "query_inductance_coil_config_info oid=%c");

void
command_config_power_loss_check(uint32_t *args)
{
    oid_alloc(args[0], command_config_power_loss_check, 1);
}
DECL_COMMAND(command_config_power_loss_check,
             "config_power_loss_check oid=%c clock=%u power_loss_trigger_time=%u report_interval=%u"
             " duty_threshold=%u debounce_threshold=%u type_confirm_threshold=%u");

void command_update_report_interval(uint32_t *args) { }
DECL_COMMAND(command_update_report_interval, "update_report_interval oid=%c report_interval=%u");

void command_enable_power_loss(uint32_t *args) { }
DECL_COMMAND(command_enable_power_loss,
             "enable_power_loss oid=%c enable=%u print_flag=%u move_line=%u");

void
command_query_power_loss_stepper_info(uint32_t *args)
{
    sendf("power_loss_stepper_info_result oid=%c result=%u", args[0], 1);
}
DECL_COMMAND(command_query_power_loss_stepper_info,
             "query_power_loss_stepper_info oid=%c type=%u index=%u");

void
command_query_power_loss_flash_valid(uint32_t *args)
{
    sendf("power_loss_flash_valid oid=%c last_seq=%u valid_sector_count=%u env_flag=%u"
          " save_stepper_num=%u", args[0], 0, 0, 0, 0);
}
DECL_COMMAND(command_query_power_loss_flash_valid, "query_power_loss_flash_valid oid=%c");

void
command_query_power_loss_status(uint32_t *args)
{
    sendf("power_loss_status oid=%c high_level=%u low_level=%u voltage_type=%u power_loss_flag=%u"
          " initialized=%u", args[0], 0xffffffff, 0xffffffff, 0xff, 0, 1);
}
DECL_COMMAND(command_query_power_loss_status, "query_power_loss_status oid=%c");
