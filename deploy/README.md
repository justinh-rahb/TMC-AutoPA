# deploy/

Development scaffolding, not part of the module.

**You do not need anything in here to use TMC-AutoPA.** Normal installation is
two lines in the root [README](../README.md): symlink `extras/tmc_autopa.py`
into `klippy/extras/` and add `[tmc_autopa]` to `printer.cfg`.

These are throwaway helpers for pushing the module onto a specific test machine
during development, kept because the pattern generalises.

## `u1/`

Targets a Snapmaker U1 — a four-tool machine on a vendor Klipper fork with a
read-only root filesystem. Useful as a worked example of two awkward cases:

- **Vendor forks.** The U1's fork drops `MCU_TMC_uart.get_mcu()`, which upstream
  has. Run `tests/test_load.py /path/to/klipper` against any fork before
  installing; it reports the real class surface rather than trusting stubs.
- **Toolchangers.** `G1 E...` drives the *active* extruder, so the overlay
  config names one explicitly and the module refuses to run against a
  non-active tool.

`deploy.sh --probe` inspects a target without changing anything: locates
`klippy/extras`, tests candidate config directories for real writability (a
`touch` test — root reports writable on read-only mounts), shows which
`[include]` lines `printer.cfg` actually has, and finds the Klipper init script.

Adapting it to another machine means editing the candidate path lists at the top.
