# Lattice Hardware Validation

This document tracks hardware validation for the LiteX-Boards Lattice targets.
Use it with one or more dev kits connected.

## Common Commands

Build without synthesis:

```sh
python3 -m litex_boards.targets.<target> \
  --build --no-compile \
  --uart-name=stub \
  --cpu-type=vexriscv \
  --cpu-variant=minimal
```

Load and test:

```sh
python3 -m litex_boards.targets.<target> --load
litex_term /dev/ttyUSB0
```

BIOS checks:

```text
mem_test
mem_speed
sdram_test
```

## OrangeCrab r0.2 85F timing build

For 512 MiB DDR3L at 800 MT/s, use a 100 MHz system clock and 400 MHz DDR
clock with x1 command gearing. This configuration buffers the bank command
queues at depth two. The build below uses a Wishbone crossbar and disables L2.

Run from the LiteX-Boards checkout with LiteX `cb7527b6a`, OSS CAD Suite
2026-12-16 and [LiteDRAM `5338c7c`](https://github.com/boondocklabs/litedram/commit/5338c7c)
on the Python path. This LiteDRAM revision includes the command chooser changes.

```sh
export SOURCE_DATE_EPOCH=1797465600 PYTHONHASHSEED=0
python -m litex_boards.targets.gsd_orangecrab \
  --device 85F --sdram-device MT41K256M16 --sdram-rate 1:4 \
  --sdram-cmd-gearing x1 --sys-clk-freq 100e6 \
  --integrated-rom-size 32768 --bios-lto --l2-size 0 \
  --cpu-variant lite --bus-interconnect crossbar \
  --nextpnr-timingstrict --nextpnr-seed 13 --build --output-dir s8final
```

Seed 13 passed all six post-route clock checks, with 100.56 MHz for the
system clock and 208.94 MHz for sys2x. Keep strict timing enabled because
the system clock has little margin. The 475,787-byte bitstream fits the
512 KiB user slot. DDR training on this standalone image remains unverified.

## Target Matrix

| Target | UART/BIOS | Main RAM | Notes |
| --- | --- | --- | --- |
| `lattice_ecp5_evn` | Not validated | Integrated RAM | Validate LEDs and flash. |
| `lattice_ecp5_vip` | Not validated | SDRAM | Validate HDMI/SDRAM. |
| `lattice_ice40up5k_evn` | Not validated | SPRAM | Validate SPI flash/BIOS offset. |
| `lattice_certus_nx_versa` | Not validated | DDR3 | Validate DDR3/SPI flash. |
| `lattice_certuspro_nx_evn` | Not validated | Integrated RAM | Validate LEDs/buttons. |
| `lattice_certuspro_nx_versa` | Not validated | Integrated RAM | Validate PCIe. |
| `lattice_certuspro_nx_vvml` | Not validated | Integrated RAM | Validate LEDs/buttons. |
| `lattice_crosslink_nx_evn` | Not validated | SPRAM | Validate SPI flash. |
| `lattice_crosslink_nx_vip` | Not validated | HyperRAM | Validate HyperRAM. |
| `lattice_versa_ecp5` | Not validated | SDRAM | Validate Ethernet/SDRAM. |

## Peripheral Checks

### Certus-NX Versa

```sh
python3 -m litex_boards.targets.lattice_certus_nx_versa \
  --with-ddr3 --with-spi-flash --build --load
```

### CrossLink-NX EVN

```sh
python3 -m litex_boards.targets.lattice_crosslink_nx_evn \
  --with-spi-flash --build --load
```

### Versa ECP5

```sh
python3 -m litex_boards.targets.lattice_versa_ecp5 \
  --with-ethernet --build --load
```

## Programmer Checks

- Verify LatticeProgrammer/JTAG programming for each available board.
- Verify IceStorm programmer on iCE40 boards.
- Verify ecpdap/ecpprog where supported.

## Known Open Items

- No CI matrix is currently planned; validation is manual or covered by existing target tests.
