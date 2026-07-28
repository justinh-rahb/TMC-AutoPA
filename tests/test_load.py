#!/usr/bin/env python3
"""Load test: initialise tmc_autopa against a real Klipper source tree.

Verifies the module imports, parses config, registers its commands, and
resolves the StallGuard register through that tree's *real* FieldHelper and
driver field tables -- without a printer.

    python3 tests/test_load.py vendor/klipper
    python3 tests/test_load.py vendor/u1-klipper

Exit code 0 on success, 1 on failure.
"""
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


# --------------------------------------------------------------------------
# Minimal Klipper stand-ins
# --------------------------------------------------------------------------
class ConfigError(Exception):
    pass


class CommandError(Exception):
    pass


class FakeGcmd:
    def error(self, msg):
        return CommandError(msg)

    def respond_info(self, msg):
        pass

    def get(self, name, default=None):
        return default

    def get_float(self, name, default=None, **kw):
        return default

    def get_int(self, name, default=None, **kw):
        return default


class StubGCode:
    def __init__(self):
        self.commands = {}

    def register_command(self, name, cb, desc=None):
        self.commands[name] = cb

    def run_script_from_command(self, script):
        pass


class StubMcu:
    def estimated_print_time(self, eventtime):
        return eventtime


class StubMcuTmc:
    """Wraps the real FieldHelper from the tree under test."""

    def __init__(self, fields):
        self._fields = fields
        self._mcu = StubMcu()
        self.reads = []

    def get_fields(self):
        return self._fields

    def get_register(self, reg):
        self.reads.append(reg)
        return 0x1A3      # sg_result == 419


class StubDriver:
    def __init__(self, mcu_tmc):
        self.mcu_tmc = mcu_tmc


class StubToolhead:
    def get_status(self, eventtime):
        return {'homed_axes': '', 'axis_minimum': (0., 0., 0.),
                'axis_maximum': (300., 300., 300.), 'max_velocity': 300.}


class StubReactor:
    NOW = 0.

    def monotonic(self):
        return 0.

    def register_timer(self, cb, when):
        return object()

    def unregister_timer(self, t):
        pass


class StubPrinter:
    config_error = ConfigError
    command_error = CommandError

    def __init__(self, objects):
        self.objects = objects
        self.events = {}
        self._reactor = StubReactor()

    def lookup_object(self, name, default='__sentinel__'):
        if name in self.objects:
            return self.objects[name]
        if default != '__sentinel__':
            return default
        raise ConfigError("no such object '%s'" % (name,))

    def register_event_handler(self, evt, cb):
        self.events.setdefault(evt, []).append(cb)

    def get_reactor(self):
        return self._reactor


class StubConfig:
    def __init__(self, printer, name='tmc_autopa', values=None):
        self._printer = printer
        self._name = name
        self._values = values or {}

    def get_printer(self):
        return self._printer

    def get_name(self):
        return self._name

    def get(self, opt, default='__sentinel__'):
        if opt in self._values:
            return self._values[opt]
        if default == '__sentinel__':
            raise ConfigError("missing option %s" % (opt,))
        return default

    def _num(self, opt, default, cast, **kw):
        val = cast(self._values.get(opt, default))
        for bound, ok in (('minval', lambda v, b: v >= b),
                          ('maxval', lambda v, b: v <= b),
                          ('above', lambda v, b: v > b),
                          ('below', lambda v, b: v < b)):
            if bound in kw and kw[bound] is not None:
                if not ok(val, kw[bound]):
                    raise ConfigError("%s=%s violates %s=%s"
                                      % (opt, val, bound, kw[bound]))
        return val

    def getfloat(self, opt, default=None, **kw):
        return self._num(opt, default, float, **kw)

    def getint(self, opt, default=None, **kw):
        return self._num(opt, default, int, **kw)

    def getchoice(self, opt, choices, default='__sentinel__'):
        key = self._values.get(opt, default)
        if key == '__sentinel__':
            raise ConfigError("missing option %s" % (opt,))
        if key not in choices:
            raise ConfigError("%s=%s not in %s" % (opt, key, list(choices)))
        return choices[key]

    def getboolean(self, opt, default=None):
        val = self._values.get(opt, default)
        if isinstance(val, str):
            return val.strip().lower() in ('1', 'true', 'yes', 'on')
        return bool(val)


# --------------------------------------------------------------------------
def load_tree_fields(tree):
    """Import the tree's real tmc2209 tables + FieldHelper."""
    klippy = os.path.join(tree, 'klippy')
    if not os.path.isdir(klippy):
        raise SystemExit("not a Klipper tree: %s" % (tree,))
    # klippy imports pyserial at module scope; stub it out for a dry load.
    for mod in ('serial',):
        sys.modules.setdefault(mod, types.ModuleType(mod))
    sys.path.insert(0, klippy)
    import extras.tmc2209 as tmc2209
    import extras.tmc as tmc
    return tmc2209, tmc.FieldHelper(tmc2209.Fields)


def main():
    tree = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, 'vendor',
                                                              'klipper')
    print("=" * 66)
    print("tmc_autopa load test against: %s" % tree)
    print("=" * 66)

    tmc2209, fields = load_tree_fields(tree)
    print("[ok] imported tree tmc2209: SG_RESULT=%s field=%s"
          % (hex(tmc2209.Registers['SG_RESULT']),
             list(tmc2209.Fields['SG_RESULT'])))

    # Introspect the tree's REAL MCU_TMC_uart. Stubs below necessarily provide
    # whatever this module calls, so they cannot catch a method a fork has
    # dropped -- check the actual class instead. (u1-klipper has no get_mcu.)
    import extras.tmc_uart as tmc_uart
    real = tmc_uart.MCU_TMC_uart
    have = {m: hasattr(real, m)
            for m in ('get_register', 'set_register', 'get_fields',
                      'get_mcu', 'get_tmc_frequency')}
    print("[ok] tree MCU_TMC_uart methods: "
          + ", ".join("%s=%s" % (m, 'yes' if v else 'NO')
                      for m, v in have.items()))
    for required in ('get_register', 'get_fields'):
        if not have[required]:
            print("[FAIL] tree MCU_TMC_uart lacks %s(), which this module "
                  "depends on unconditionally" % (required,))
            return 1
    if not have['get_mcu']:
        print("     note: no get_mcu() on this tree -- module must fall back "
              "to the primary MCU for print_time correlation")

    sys.path.insert(0, os.path.join(ROOT, 'extras'))
    import tmc_autopa
    print("[ok] imported tmc_autopa")

    gcode = StubGCode()
    mcu_tmc = StubMcuTmc(fields)
    printer = StubPrinter({
        'gcode': gcode,
        'mcu': StubMcu(),
        'toolhead': StubToolhead(),
        'extruder': object(),
        'tmc2209 extruder': StubDriver(mcu_tmc),
    })

    obj = tmc_autopa.load_config(StubConfig(printer))
    print("[ok] __init__ completed, config defaults parsed")
    print("     slow=%.2f fast=%.2f seg=%.2fs cycles=%d steps=%d"
          % (obj.slow_rate, obj.fast_rate, obj.segment_time, obj.cycles,
             obj.pa_steps))

    expect = {'TMC_AUTOPA_QUERY', 'TMC_AUTOPA_TRACE', 'TMC_AUTOPA_CALIBRATE'}
    missing = expect - set(gcode.commands)
    if missing:
        print("[FAIL] commands not registered: %s" % (sorted(missing),))
        return 1
    print("[ok] registered commands: %s" % (sorted(gcode.commands),))

    if 'klippy:connect' not in printer.events:
        print("[FAIL] no klippy:connect handler registered")
        return 1
    for cb in printer.events['klippy:connect']:
        cb()
    print("[ok] klippy:connect ran; resolved %s/%s via driver auto-detect"
          % (obj.sg_reg, obj.sg_field))

    if obj.sg_reg != 'SG_RESULT' or obj.sg_field != 'sg_result':
        print("[FAIL] unexpected register/field resolution")
        return 1

    # SET_TMC_FIELD is muxed on the driver suffix, so this must be the
    # stepper name and not the section name.
    if obj.stepper_name != 'extruder':
        print("[FAIL] stepper_name resolved to %r, want 'extruder'"
              % (obj.stepper_name,))
        return 1
    print("[ok] SET_TMC_FIELD mux target: STEPPER=%s" % (obj.stepper_name,))

    for f in ('en_spreadcycle', 'tpwmthrs'):
        if fields.lookup_register(f, None) is None:
            print("[FAIL] tree has no '%s' field; StealthChop forcing "
                  "would break" % (f,))
            return 1
    print("[ok] StealthChop fields present: en_spreadcycle, tpwmthrs")

    val = obj.mcu_tmc.get_register(obj.sg_reg)
    sg = obj.mcu_tmc.get_fields().get_field(obj.sg_field, val)
    if sg != 419:
        print("[FAIL] field decode wrong: got %s want 419" % (sg,))
        return 1
    print("[ok] field decode through tree FieldHelper: 0x1A3 -> %d" % (sg,))

    # transient_frac + settle_frac must not overlap
    if obj.transient_frac + obj.settle_frac >= 1.0:
        print("[FAIL] transient/settle windows overlap")
        return 1
    print("[ok] transient/settle windows disjoint (%.2f + %.2f)"
          % (obj.transient_frac, obj.settle_frac))

    if obj.mode not in ('air', 'bed'):
        print("[FAIL] bad default mode %r" % (obj.mode,))
        return 1
    print("[ok] pattern mode: %s (bed line %.0fmm at X%.1f Y%.1f Z%.2f)"
          % (obj.mode, obj.cycles * 2 * obj.bed_segment_mm,
             obj.bed_x, obj.bed_y, obj.bed_z))

    # bed mode must refuse when axes aren't homed -- it moves the nozzle to
    # the plate, so this guard is load-bearing.
    bed = tmc_autopa.load_config(StubConfig(printer, values={'mode': 'bed'}))
    for cb in printer.events['klippy:connect']:
        cb()
    bed._mode = 'bed'
    try:
        bed._check_bed_geometry(FakeGcmd(), 0.03)
        print("[FAIL] bed mode did not refuse with unhomed axes")
        return 1
    except CommandError as e:
        print("[ok] bed mode refuses unhomed: %s" % (str(e)[:58],))

    print("\nRESULT: module loads cleanly against this tree")
    return 0


if __name__ == '__main__':
    sys.exit(main())
