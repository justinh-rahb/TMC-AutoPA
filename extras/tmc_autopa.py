# Automatic pressure advance calibration from TMC StallGuard load feedback
#
# Copyright (C) 2026  Justin Hayes
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Measures extruder load via the TMC driver's StallGuard result register while
# stepping the extruder between two very different volumetric flow rates. The
# pressure advance value that produces the smallest load transient across those
# velocity steps is the correct one.
#
# Works against stock Klipper: uses only the existing tmc2209/tmc2240 register
# read path, no MCU firmware changes.

import logging

# StallGuard result register / field names, by driver type. SG_RESULT rises as
# load falls, so extruder load is inversely proportional to these readings.
SG_REGISTERS = [
    ('SG_RESULT', 'sg_result'),     # tmc2209
    ('SG4_RESULT', 'sg4_result'),   # tmc2240
]

DRIVER_PREFIXES = ['tmc2209', 'tmc2240']


class TMCAutoPACalibrate:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.name = config.get_name().split()[-1]
        self.extruder_name = config.get('extruder', 'extruder')
        self.driver_name = config.get('driver', None)

        # Flow rates in mm/s of *filament*, not toolhead travel. The ratio
        # between them is what matters -- a large step makes the pressure
        # transient easy to see. A ratio of roughly 10x works well.
        self.slow_rate = config.getfloat('slow_rate', 1.0, above=0.)
        self.fast_rate = config.getfloat('fast_rate', 10.0, above=0.)
        # Segments are specified in time, not length, so both flow rates get
        # the same number of samples and the run duration is predictable.
        # Length is derived per segment as rate * segment_time.
        self.segment_time = config.getfloat('segment_time', 0.6, above=0.)
        self.cycles = config.getint('cycles', 3, minval=1)

        # Pressure advance search space
        self.pa_min = config.getfloat('pa_min', 0.0, minval=0.)
        self.pa_max = config.getfloat('pa_max', 0.100, above=0.)
        self.pa_steps = config.getint('pa_steps', 8, minval=3)

        self.sample_period = config.getfloat('sample_period', 0.004, above=0.)
        # Fraction of each segment treated as transient (measured right after
        # the velocity step) vs. settled plateau (measured at the end).
        self.transient_frac = config.getfloat('transient_frac', 0.35,
                                              above=0., below=1.)
        self.settle_frac = config.getfloat('settle_frac', 0.35,
                                           above=0., below=1.)
        self.temp = config.getfloat('temp', 0., minval=0.)

        # StallGuard4 is only valid in StealthChop. Rather than failing when
        # the driver is in SpreadCycle, switch it for the duration of the
        # test and put it back afterwards.
        self.force_stealthchop = config.getboolean('force_stealthchop', True)
        self.stepper_name = None

        # 'air'  -- extrude in mid-air; needs no bed geometry, works anywhere.
        # 'bed'  -- draw lines on the plate at layer height. Slower to set up,
        #           but develops the melt-zone back pressure that pressure
        #           advance actually models. Air mode measured no PA response;
        #           the missing back pressure is the leading suspect.
        self.mode = config.getchoice('mode', {'air': 'air', 'bed': 'bed'},
                                     'air')
        self.bed_x = config.getfloat('bed_x', 20.0)
        self.bed_y = config.getfloat('bed_y', 20.0)
        self.bed_z = config.getfloat('bed_z', 0.25, above=0.)
        self.bed_segment_mm = config.getfloat('bed_segment_mm', 25.0, above=0.)
        self.line_width = config.getfloat('line_width', 0.6, above=0.)
        self.travel_z = config.getfloat('travel_z', 5.0, above=0.)
        self.travel_speed = config.getfloat('travel_speed', 150.0, above=0.)
        self.prime_mm = config.getfloat('prime_mm', 2.0, minval=0.)

        # Active values for a run; TRACE can override them per invocation so
        # the usable flow-rate window can be found without a Klipper restart.
        self._slow = self.slow_rate
        self._fast = self.fast_rate
        self._cycles = self.cycles
        self._segtime = self.segment_time
        self._mode = self.mode
        self._bed_x = self.bed_x
        self._bed_y = self.bed_y
        self._bed_z = self.bed_z

        self.mcu_tmc = None
        self.sg_reg = self.sg_field = None
        self._samples = []
        self._sample_timer = None
        self._mcu = None

        self.printer.register_event_handler("klippy:connect", self._connect)
        gcode = self.printer.lookup_object('gcode')
        gcode.register_command('TMC_AUTOPA_CALIBRATE',
                               self.cmd_TMC_AUTOPA_CALIBRATE,
                               desc=self.cmd_TMC_AUTOPA_CALIBRATE_help)
        gcode.register_command('TMC_AUTOPA_QUERY',
                               self.cmd_TMC_AUTOPA_QUERY,
                               desc=self.cmd_TMC_AUTOPA_QUERY_help)
        gcode.register_command('TMC_AUTOPA_TRACE',
                               self.cmd_TMC_AUTOPA_TRACE,
                               desc=self.cmd_TMC_AUTOPA_TRACE_help)

    # ------------------------------------------------------------------
    # Setup
    # ------------------------------------------------------------------
    def _connect(self):
        driver, driver_name = self._find_driver()
        # SET_TMC_FIELD is muxed on the driver section's suffix, e.g.
        # '[tmc2209 extruder1]' -> STEPPER=extruder1.
        self.stepper_name = driver_name.split()[-1]
        self.mcu_tmc = driver.mcu_tmc
        fields = self.mcu_tmc.get_fields()
        for reg, field in SG_REGISTERS:
            if field in fields.all_fields.get(reg, {}):
                self.sg_reg, self.sg_field = reg, field
                break
        if self.sg_reg is None:
            raise self.printer.config_error(
                "tmc_autopa: driver for '%s' exposes no StallGuard result "
                "register" % (self.extruder_name,))
        self._mcu = self._lookup_mcu()

    def _lookup_mcu(self):
        # Only needed to map host eventtime -> print_time. Upstream exposes
        # MCU_TMC_uart.get_mcu(), but not every fork does, so fall back. The
        # print_time domain is shared across MCUs, so the primary one is
        # equivalent for correlating samples against move boundaries.
        get_mcu = getattr(self.mcu_tmc, 'get_mcu', None)
        if get_mcu is not None:
            try:
                mcu = get_mcu()
                if mcu is not None:
                    return mcu
            except Exception:
                logging.exception("tmc_autopa: mcu_tmc.get_mcu() failed")
        for attr in ('mcu_uart', 'mcu_tmc_uart'):
            inner = getattr(self.mcu_tmc, attr, None)
            inner_get = getattr(inner, 'get_mcu', None)
            if inner_get is not None:
                try:
                    return inner_get()
                except Exception:
                    pass
        return self.printer.lookup_object('mcu')

    def _find_driver(self):
        if self.driver_name is not None:
            drv = self.printer.lookup_object(self.driver_name, None)
            if drv is None:
                raise self.printer.config_error(
                    "tmc_autopa: no such driver '%s'" % (self.driver_name,))
            return drv, self.driver_name
        for prefix in DRIVER_PREFIXES:
            name = '%s %s' % (prefix, self.extruder_name)
            drv = self.printer.lookup_object(name, None)
            if drv is not None:
                return drv, name
        raise self.printer.config_error(
            "tmc_autopa: no StallGuard-capable TMC driver found for '%s'. "
            "Set 'driver:' explicitly." % (self.extruder_name,))

    def _check_active_extruder(self, gcmd):
        # On a toolchanger 'G1 E...' drives whichever extruder is currently
        # active, not the one named in our config. Without this guard the
        # module would happily measure -- and rewrite the pressure advance of
        # -- a completely different toolhead. Refuse rather than auto-switch,
        # since activating a tool is a physical operation.
        toolhead = self.printer.lookup_object('toolhead')
        target = self.printer.lookup_object(self.extruder_name, None)
        if target is None:
            raise gcmd.error("tmc_autopa: no extruder '%s'"
                             % (self.extruder_name,))
        active = toolhead.get_extruder()
        if active is not target:
            active_name = getattr(active, 'name', None) or '<unknown>'
            raise gcmd.error(
                "tmc_autopa: configured for '%s' but '%s' is currently "
                "active. Select the target tool first (ACTIVATE_EXTRUDER "
                "EXTRUDER=%s, or your tool-change macro), then re-run."
                % (self.extruder_name, active_name, self.extruder_name))

    def _set_tmc_field(self, field, value):
        gcode = self.printer.lookup_object('gcode')
        gcode.run_script_from_command(
            "SET_TMC_FIELD STEPPER=%s FIELD=%s VALUE=%d"
            % (self.stepper_name, field, value))

    def _read_reg(self, reg):
        # TPWMTHRS and friends are WRITE-ONLY on the TMC2209 -- a UART read
        # returns 0, not the value in the chip. Saving that and "restoring" it
        # would silently clobber the driver's configured threshold. Klipper
        # caches every register it writes, so prefer the cache and only fall
        # back to a real read for registers it has never written.
        fields = self.mcu_tmc.get_fields()
        cached = getattr(fields, 'registers', {}).get(reg)
        if cached is not None:
            return cached
        return self.mcu_tmc.get_register(reg)

    def _enter_stealthchop(self, gcmd):
        # StallGuard4 is only valid in StealthChop; in SpreadCycle SG_RESULT
        # is meaningless and a sweep would score pure noise. Returns the state
        # to hand back to _restore_stealthchop(), or None if nothing changed.
        fields = self.mcu_tmc.get_fields()
        try:
            spread = fields.get_field('en_spreadcycle', self._read_reg('GCONF'))
            tpwmthrs = fields.get_field('tpwmthrs',
                                        self._read_reg('TPWMTHRS'))
        except Exception as e:
            gcmd.respond_info(
                "tmc_autopa: could not read driver mode (%s) -- proceeding "
                "without touching it. If results look like noise, check that "
                "the driver is in StealthChop." % (e,))
            return None
        if not spread and tpwmthrs == 0:
            return None                      # already always-StealthChop
        if not self.force_stealthchop:
            gcmd.respond_info(
                "tmc_autopa: WARNING - driver is not in permanent StealthChop "
                "(en_spreadcycle=%d tpwmthrs=%d) and force_stealthchop is "
                "disabled. StallGuard4 results will be unreliable."
                % (spread, tpwmthrs))
            return None
        saved = {'en_spreadcycle': spread, 'tpwmthrs': tpwmthrs}
        gcmd.respond_info(
            "tmc_autopa: forcing StealthChop for the test "
            "(en_spreadcycle=%d tpwmthrs=%d will be restored)"
            % (spread, tpwmthrs))
        # tpwmthrs=0 disables the StealthChop->SpreadCycle velocity switch, so
        # the driver stays in StealthChop across both test flow rates.
        self._set_tmc_field('en_spreadcycle', 0)
        self._set_tmc_field('tpwmthrs', 0)
        return saved

    def _restore_stealthchop(self, saved):
        if not saved:
            return
        for field in ('tpwmthrs', 'en_spreadcycle'):
            try:
                self._set_tmc_field(field, saved[field])
            except Exception:
                logging.exception(
                    "tmc_autopa: failed restoring %s=%s -- driver may be left "
                    "in StealthChop; run INIT_TMC STEPPER=%s or restart "
                    "Klipper", field, saved[field], self.stepper_name)

    # ------------------------------------------------------------------
    # Sampling
    # ------------------------------------------------------------------
    def _sample_cb(self, eventtime):
        try:
            val = self.mcu_tmc.get_register(self.sg_reg)
            sg = self.mcu_tmc.get_fields().get_field(self.sg_field, val)
        except Exception:
            # A dropped UART frame is normal under load; skip the sample
            # rather than aborting the run.
            return eventtime + self.sample_period
        self._samples.append((self._mcu.estimated_print_time(eventtime), sg))
        return eventtime + self.sample_period

    def _start_sampling(self):
        self._samples = []
        reactor = self.printer.get_reactor()
        self._sample_timer = reactor.register_timer(self._sample_cb,
                                                    reactor.NOW)

    def _stop_sampling(self):
        if self._sample_timer is not None:
            self.printer.get_reactor().unregister_timer(self._sample_timer)
            self._sample_timer = None

    def _window(self, t_start, t_end):
        return [sg for (t, sg) in self._samples if t_start <= t < t_end]

    # ------------------------------------------------------------------
    # Test move
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # On-bed pattern
    # ------------------------------------------------------------------
    def _e_per_mm(self):
        # Extrusion per mm of travel for the configured line cross-section.
        extruder = self.printer.lookup_object(self.extruder_name)
        area = getattr(extruder, 'filament_area', None)
        if not area:
            area = 3.14159265 * (1.75 * 0.5) ** 2
        return (self.line_width * self._bed_z) / area

    def _check_bed_geometry(self, gcmd, e_per_mm):
        toolhead = self.printer.lookup_object('toolhead')
        eventtime = self.printer.get_reactor().monotonic()
        st = toolhead.get_status(eventtime)

        homed = st.get('homed_axes', '')
        missing = [a for a in 'xyz' if a not in homed]
        if missing:
            raise gcmd.error(
                "tmc_autopa: bed mode needs X, Y and Z homed (missing: %s). "
                "Run G28 first." % (", ".join(missing).upper(),))

        row_len = self._cycles * 2 * self.bed_segment_mm
        x_end = self._bed_x + row_len
        amin, amax = st.get('axis_minimum'), st.get('axis_maximum')
        if amin is not None and amax is not None:
            if not (amin[0] <= self._bed_x and x_end <= amax[0]):
                raise gcmd.error(
                    "tmc_autopa: line spans X %.1f..%.1f which is outside the "
                    "machine limits %.1f..%.1f. Reduce bed_segment_mm or "
                    "cycles, or move bed_x."
                    % (self._bed_x, x_end, amin[0], amax[0]))
            if not (amin[1] <= self._bed_y <= amax[1]):
                raise gcmd.error("tmc_autopa: bed_y %.1f outside limits "
                                 "%.1f..%.1f"
                                 % (self._bed_y, amin[1], amax[1]))

        # Travel speed is derived from the requested filament rate, so a high
        # fast_rate on a thin line can demand an impossible head speed.
        v_fast = self._fast / e_per_mm
        max_v = st.get('max_velocity', 0.) or 0.
        if max_v and v_fast > max_v:
            raise gcmd.error(
                "tmc_autopa: fast_rate %.1f mm/s of filament needs %.0f mm/s "
                "of head travel on a %.2fx%.2f line, but max_velocity is "
                "%.0f. Lower fast_rate, or widen line_width / bed_z."
                % (self._fast, v_fast, self.line_width, self._bed_z, max_v))
        return row_len, v_fast

    def _run_pattern_bed(self, gcmd):
        # Draws a single line, alternating flow rate along its length. Unlike
        # air mode this develops real melt-zone back pressure, which is what
        # pressure advance actually models.
        toolhead = self.printer.lookup_object('toolhead')
        gcode = self.printer.lookup_object('gcode')

        e_per_mm = self._e_per_mm()
        row_len, v_fast = self._check_bed_geometry(gcmd, e_per_mm)
        gcmd.respond_info(
            "tmc_autopa: bed mode -- line %.1fmm at X%.1f Y%.1f Z%.2f, "
            "%.3f mm E/mm, travel %.0f..%.0f mm/s"
            % (row_len, self._bed_x, self._bed_y, self._bed_z, e_per_mm,
               self._slow / e_per_mm, v_fast))

        gcode.run_script_from_command(
            "G90\n"
            "G1 Z%.3f F%.0f\n"
            "G1 X%.3f Y%.3f F%.0f\n"
            "G1 Z%.3f F600\n"
            "M83"
            % (self.travel_z, self.travel_speed * 60.,
               self._bed_x, self._bed_y, self.travel_speed * 60.,
               self._bed_z))
        if self.prime_mm > 0.:
            # Prime so the first measured segment isn't fighting a void.
            gcode.run_script_from_command("G1 E%.4f F300" % (self.prime_mm,))
            toolhead.wait_moves()

        t_base = toolhead.get_last_move_time()
        bounds, rates = [], []
        x = self._bed_x
        for _ in range(self._cycles):
            for rate in (self._slow, self._fast):
                x += self.bed_segment_mm
                gcode.run_script_from_command(
                    "G1 X%.3f E%.5f F%.1f"
                    % (x, self.bed_segment_mm * e_per_mm,
                       (rate / e_per_mm) * 60.))
                toolhead.register_lookahead_callback(bounds.append)
                rates.append(rate)
        toolhead.wait_moves()

        # Always lift, even if scoring later fails, so the nozzle isn't parked
        # on the plate.
        gcode.run_script_from_command("G1 Z%.3f F600" % (self.travel_z,))
        toolhead.wait_moves()

        edges, t_prev = [], t_base
        for rate, t_end in zip(rates, bounds):
            edges.append((rate, t_prev, t_end))
            t_prev = t_end
        return edges

    # ------------------------------------------------------------------
    # Air pattern
    # ------------------------------------------------------------------
    def _run_pattern(self, gcmd):
        if self._mode == 'bed':
            return self._run_pattern_bed(gcmd)
        # Extrudes in mid-air. Needs no bed geometry, but develops far less
        # back pressure than a nozzle at layer height -- see README.
        toolhead = self.printer.lookup_object('toolhead')
        gcode = self.printer.lookup_object('gcode')
        gcode.run_script_from_command("M83")

        # One flush here is harmless -- it just establishes the start time.
        # Intermediate flushes are not: get_last_move_time() drains the
        # lookahead queue, which would decelerate the extruder to a stop at
        # every segment boundary and destroy the velocity step this is trying
        # to measure. Lookahead callbacks report each segment's end print_time
        # without perturbing the motion.
        t_base = toolhead.get_last_move_time()
        bounds, rates = [], []
        slow, fast = self._slow, self._fast
        for _ in range(self._cycles):
            for rate in (slow, fast):
                gcode.run_script_from_command(
                    "G1 E%.5f F%.1f"
                    % (rate * self._segtime, rate * 60.))
                toolhead.register_lookahead_callback(bounds.append)
                rates.append(rate)
        toolhead.wait_moves()

        edges, t_prev = [], t_base
        for rate, t_end in zip(rates, bounds):
            edges.append((rate, t_prev, t_end))
            t_prev = t_end
        return edges

    def _score(self, edges):
        # For each transition into a segment, compare the load right after the
        # velocity step against the settled load at the end of that segment.
        # Correct PA -> the extruder arrives at the new pressure immediately
        # and the two agree. Too little PA -> pressure lags (load undershoots).
        # Too much -> the extruder overdrives (load overshoots).
        devs = []
        for (rate, t0, t1) in edges:
            span = t1 - t0
            if span <= 0.:
                continue
            trans = self._window(t0, t0 + span * self.transient_frac)
            settle = self._window(t1 - span * self.settle_frac, t1)
            if len(trans) < 2 or len(settle) < 2:
                continue
            m_trans = sum(trans) / float(len(trans))
            m_settle = sum(settle) / float(len(settle))
            if m_settle <= 0.:
                continue
            # SG_RESULT falls as load rises, so negate to express the
            # deviation in load terms: positive == load overshoot.
            devs.append(-(m_trans - m_settle) / m_settle)
        if not devs:
            return None, None, 0
        signed = sum(devs) / float(len(devs))
        magnitude = sum(abs(d) for d in devs) / float(len(devs))
        return signed, magnitude, len(devs)

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    cmd_TMC_AUTOPA_QUERY_help = "Report a single StallGuard reading"

    def cmd_TMC_AUTOPA_QUERY(self, gcmd):
        val = self.mcu_tmc.get_register(self.sg_reg)
        sg = self.mcu_tmc.get_fields().get_field(self.sg_field, val)
        gcmd.respond_info("tmc_autopa: %s=%d (driver %s)"
                          % (self.sg_reg, sg, self.extruder_name))

    # ------------------------------------------------------------------
    # Trace capture / signal quality
    # ------------------------------------------------------------------
    @staticmethod
    def _mean_sd(vals):
        n = len(vals)
        if n < 2:
            return (vals[0] if n else 0.), 0.
        m = sum(vals) / float(n)
        var = sum((x - m) ** 2 for x in vals) / float(n - 1)
        return m, var ** 0.5

    def _diagnostics(self, edges):
        # Answers the only question that matters before trusting a sweep:
        # is the load transient actually resolvable at the rate we achieved?
        if len(self._samples) < 2:
            return None
        span = self._samples[-1][0] - self._samples[0][0]
        per_seg, noises, amps = [], [], []
        for (rate, t0, t1) in edges:
            seg_span = t1 - t0
            if seg_span <= 0.:
                continue
            per_seg.append(len(self._window(t0, t1)))
            settle = self._window(t1 - seg_span * self.settle_frac, t1)
            trans = self._window(t0, t0 + seg_span * self.transient_frac)
            if len(settle) >= 2 and len(trans) >= 2:
                m_s, sd_s = self._mean_sd(settle)
                m_t, _ = self._mean_sd(trans)
                noises.append(sd_s)
                amps.append(abs(m_t - m_s))
        noise = sum(noises) / float(len(noises)) if noises else 0.
        amp = sum(amps) / float(len(amps)) if amps else 0.
        d = {
            'samples': len(self._samples),
            'span': span,
            'hz': len(self._samples) / span if span > 0. else 0.,
            'per_seg_min': min(per_seg) if per_seg else 0,
            'per_seg_max': max(per_seg) if per_seg else 0,
            'noise': noise,
            'amp': amp,
            'snr': (amp / noise) if noise > 0. else float('inf'),
        }
        d['trans_samples'] = int(d['per_seg_min'] * self.transient_frac)
        return d

    def _report_diagnostics(self, gcmd, d):
        gcmd.respond_info(
            "tmc_autopa: %d samples over %.2fs (%.0f Hz effective)\n"
            "  per segment: %d..%d samples, ~%d in the transient window\n"
            "  settled noise sd %.2f, transient amplitude %.2f, SNR %.1f"
            % (d['samples'], d['span'], d['hz'], d['per_seg_min'],
               d['per_seg_max'], d['trans_samples'], d['noise'], d['amp'],
               d['snr']))
        # Heuristics, not hard limits: below these the sweep is guesswork.
        problems = []
        if d['trans_samples'] < 5:
            problems.append(
                "only ~%d samples land in the transient window (want >=5) -- "
                "raise sample_period resolution or segment_time"
                % (d['trans_samples'],))
        if d['snr'] < 3.:
            problems.append(
                "SNR %.1f is too low to separate the transient from noise "
                "(want >=3) -- increase the gap between slow_rate and "
                "fast_rate, or raise cycles" % (d['snr'],))
        if d['amp'] == 0.:
            problems.append(
                "no transient at all -- is the driver in SpreadCycle, or the "
                "extruder unloaded?")
        if problems:
            gcmd.respond_info("tmc_autopa: SIGNAL QUALITY WARNINGS")
            for p in problems:
                gcmd.respond_info("  - " + p)
        else:
            gcmd.respond_info(
                "tmc_autopa: signal looks usable for calibration")
        return not problems

    cmd_TMC_AUTOPA_TRACE_help = \
        "Run one test pattern and dump raw StallGuard samples to CSV"

    def cmd_TMC_AUTOPA_TRACE(self, gcmd):
        path = gcmd.get('FILE', '/tmp/tmc_autopa_trace.csv')
        self._slow = gcmd.get_float('SLOW', self.slow_rate, above=0.)
        self._fast = gcmd.get_float('FAST', self.fast_rate, above=self._slow)
        self._cycles = gcmd.get_int('CYCLES', self.cycles, minval=1)
        self._segtime = gcmd.get_float('SEGTIME', self.segment_time, above=0.)
        self._mode = gcmd.get('MODE', self.mode).strip().lower()
        if self._mode not in ('air', 'bed'):
            raise gcmd.error("tmc_autopa: MODE must be 'air' or 'bed'")
        # Position overrides matter for sweeps: without them every run would
        # draw over the previous line, putting the nozzle down onto existing
        # plastic instead of the plate.
        self._bed_x = gcmd.get_float('BED_X', self.bed_x)
        self._bed_y = gcmd.get_float('BED_Y', self.bed_y)
        self._bed_z = gcmd.get_float('BED_Z', self.bed_z, above=0.)
        extruder = self.printer.lookup_object(self.extruder_name)
        if not extruder.get_heater().can_extrude:
            raise gcmd.error("tmc_autopa: extruder too cold to trace")
        self._check_active_extruder(gcmd)
        gcode = self.printer.lookup_object('gcode')
        toolhead = self.printer.lookup_object('toolhead')
        stepper = extruder.extruder_stepper
        saved_pa = stepper.get_status(0.)['pressure_advance']
        pa = gcmd.get_float('PA', saved_pa, minval=0.)

        saved_chop = self._enter_stealthchop(gcmd)
        gcode.run_script_from_command(
            "SET_PRESSURE_ADVANCE EXTRUDER=%s ADVANCE=%.6f"
            % (self.extruder_name, pa))
        self._start_sampling()
        try:
            edges = self._run_pattern(gcmd)
        finally:
            self._stop_sampling()
            toolhead.wait_moves()
            gcode.run_script_from_command(
                "SET_PRESSURE_ADVANCE EXTRUDER=%s ADVANCE=%.6f"
                % (self.extruder_name, saved_pa))
            self._restore_stealthchop(saved_chop)

        if not self._samples:
            raise gcmd.error("tmc_autopa: captured no samples")

        t0_run = self._samples[0][0]
        try:
            with open(path, 'w') as f:
                f.write("# tmc_autopa trace  pa=%.6f  extruder=%s  reg=%s "
                        "mode=%s slow=%.2f fast=%.2f\n"
                        % (pa, self.extruder_name, self.sg_reg, self._mode,
                           self._slow, self._fast))
                f.write("t_rel,sg,segment,rate,phase\n")
                for (t, sg) in self._samples:
                    seg = rate = -1
                    phase = 'idle'
                    for i, (r, a, b) in enumerate(edges):
                        if a <= t < b:
                            seg, rate = i, r
                            span = b - a
                            if t < a + span * self.transient_frac:
                                phase = 'transient'
                            elif t >= b - span * self.settle_frac:
                                phase = 'settle'
                            else:
                                phase = 'mid'
                            break
                    f.write("%.6f,%d,%d,%.3f,%s\n"
                            % (t - t0_run, sg, seg, rate, phase))
        except IOError as e:
            raise gcmd.error("tmc_autopa: cannot write '%s': %s" % (path, e))

        gcmd.respond_info("tmc_autopa: wrote %d samples to %s"
                          % (len(self._samples), path))
        d = self._diagnostics(edges)
        if d is not None:
            self._report_diagnostics(gcmd, d)

    cmd_TMC_AUTOPA_CALIBRATE_help = \
        "Sweep pressure advance and pick the value with the smallest " \
        "StallGuard load transient"

    def cmd_TMC_AUTOPA_CALIBRATE(self, gcmd):
        pa_min = gcmd.get_float('PA_MIN', self.pa_min, minval=0.)
        pa_max = gcmd.get_float('PA_MAX', self.pa_max, above=pa_min)
        steps = gcmd.get_int('STEPS', self.pa_steps, minval=3)
        apply_result = gcmd.get_int('APPLY', 1) != 0
        self._slow = gcmd.get_float('SLOW', self.slow_rate, above=0.)
        self._fast = gcmd.get_float('FAST', self.fast_rate, above=self._slow)
        self._cycles = gcmd.get_int('CYCLES', self.cycles, minval=1)
        self._segtime = gcmd.get_float('SEGTIME', self.segment_time, above=0.)
        self._mode = gcmd.get('MODE', self.mode).strip().lower()
        if self._mode not in ('air', 'bed'):
            raise gcmd.error("tmc_autopa: MODE must be 'air' or 'bed'")
        # Position overrides matter for sweeps: without them every run would
        # draw over the previous line, putting the nozzle down onto existing
        # plastic instead of the plate.
        self._bed_x = gcmd.get_float('BED_X', self.bed_x)
        self._bed_y = gcmd.get_float('BED_Y', self.bed_y)
        self._bed_z = gcmd.get_float('BED_Z', self.bed_z, above=0.)

        extruder = self.printer.lookup_object(self.extruder_name)
        heater = extruder.get_heater()
        if not heater.can_extrude:
            raise gcmd.error("tmc_autopa: extruder too cold to calibrate")
        self._check_active_extruder(gcmd)
        gcode = self.printer.lookup_object('gcode')
        toolhead = self.printer.lookup_object('toolhead')
        stepper = extruder.extruder_stepper

        saved_chop = self._enter_stealthchop(gcmd)
        saved_pa = stepper.get_status(0.)['pressure_advance']
        candidates = [pa_min + (pa_max - pa_min) * i / float(steps - 1)
                      for i in range(steps)]

        gcmd.respond_info(
            "tmc_autopa: sweeping %d values %.4f..%.4f on '%s' using %s"
            % (steps, pa_min, pa_max, self.extruder_name, self.sg_reg))

        results = []
        try:
            for pa in candidates:
                gcode.run_script_from_command(
                    "SET_PRESSURE_ADVANCE EXTRUDER=%s ADVANCE=%.6f"
                    % (self.extruder_name, pa))
                self._start_sampling()
                try:
                    edges = self._run_pattern(gcmd)
                finally:
                    self._stop_sampling()
                signed, magnitude, n = self._score(edges)
                if signed is None:
                    gcmd.respond_info(
                        "  PA %.4f : no usable samples (got %d readings)"
                        % (pa, len(self._samples)))
                    continue
                results.append((pa, signed, magnitude, n))
                gcmd.respond_info(
                    "  PA %.4f : deviation %+.4f  |dev| %.4f  (%d edges, "
                    "%d samples)" % (pa, signed, magnitude, n,
                                     len(self._samples)))
        finally:
            toolhead.wait_moves()
            self._restore_stealthchop(saved_chop)

        if not results:
            gcode.run_script_from_command(
                "SET_PRESSURE_ADVANCE EXTRUDER=%s ADVANCE=%.6f"
                % (self.extruder_name, saved_pa))
            raise gcmd.error(
                "tmc_autopa: no usable data. Check that the driver is in "
                "StealthChop and that the extruder is loaded and hot.")

        best = min(results, key=lambda r: r[2])
        refined = self._interpolate(results)
        chosen = refined if refined is not None else best[0]

        gcmd.respond_info(
            "tmc_autopa: best sampled PA %.4f (|dev| %.4f)"
            % (best[0], best[2]))
        if refined is not None:
            gcmd.respond_info(
                "tmc_autopa: interpolated zero-crossing PA %.4f" % (refined,))

        if apply_result:
            gcode.run_script_from_command(
                "SET_PRESSURE_ADVANCE EXTRUDER=%s ADVANCE=%.6f"
                % (self.extruder_name, chosen))
            gcmd.respond_info(
                "tmc_autopa: applied pressure_advance = %.4f\n"
                "The SAVE_CONFIG command will not store this -- add it to "
                "your [extruder] section manually." % (chosen,))
        else:
            gcode.run_script_from_command(
                "SET_PRESSURE_ADVANCE EXTRUDER=%s ADVANCE=%.6f"
                % (self.extruder_name, saved_pa))
            gcmd.respond_info("tmc_autopa: restored previous PA %.4f"
                              % (saved_pa,))

    def _interpolate(self, results):
        # The signed deviation crosses zero at the correct PA: negative below
        # (pressure lags), positive above (extruder overdrives). Linear
        # interpolation across that crossing beats picking the nearest sample.
        ordered = sorted(results, key=lambda r: r[0])
        for (pa_a, dev_a, _, _), (pa_b, dev_b, _, _) in zip(ordered,
                                                            ordered[1:]):
            if dev_a == 0.:
                return pa_a
            if (dev_a < 0.) != (dev_b < 0.):
                span = dev_b - dev_a
                if abs(span) < 1e-9:
                    return pa_a
                return pa_a + (pa_b - pa_a) * (-dev_a / span)
        return None


def load_config_prefix(config):
    return TMCAutoPACalibrate(config)


def load_config(config):
    return TMCAutoPACalibrate(config)
