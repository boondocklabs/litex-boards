# Adapteva Parallella

The platform supports the Parallella-I pinout on the XC7Z010-CLG400 and
XC7Z020-CLG400. Select the part before building. The 7010 exposes 12 expansion
GPIO pairs and the 7020 exposes 24. Use `gpio:p0` and `gpio:n0` through the
last pair in a platform extension with the I/O standard for your hardware.

| Platform resource | Signals |
| --- | --- |
| `epiphany_reset_n`, `epiphany_clk` | Epiphany reset and FPGA-generated differential reference clock |
| `elink_rx` | Eight Epiphany-to-FPGA data pairs, link clock and frame |
| `elink_tx_rd_wait`, `elink_tx_wr_wait` | Epiphany-to-FPGA backpressure |
| `elink_tx` | Eight FPGA-to-Epiphany data pairs, link clock and frame |
| `elink_rx_wait` | FPGA-to-Epiphany read and write backpressure |
| `hdmi` | Parallel transmitter input and interrupt, where fitted |
| `ps_i2c`, `turbo_mode`, `prog_io` | Board control signals |

The eLink resources describe the physical interface. An eLink controller
needs differential buffers and source-synchronous timing constraints. The
CSR target leaves the PL board pins unused and uses the board's existing PS
boot configuration for DDR and MIO.

Pin references are the [common XDC](https://github.com/parallella/parallella-hw/blob/a6bcdf844c56366525bef73d3355c75bba19e3f5/archive/constraints/parallella_z70x0_loc.xdc)
and the [7020 GPIO supplement](https://github.com/parallella/parallella-hw/blob/a6bcdf844c56366525bef73d3355c75bba19e3f5/archive/constraints/parallella_z7020_loc.xdc).

## Build and check the CSR target

Use Vivado with the selected part installed and put `bootgen` on PATH for
the PCAP binary.

```sh
python -m litex_boards.targets.adapteva_parallella --variant z7010 --build
```

The target writes `build/parallella-z7010/parallella.bit` and, with bootgen,
`parallella.bit.bin`. The PS GP0 AXI port exposes an ID register at
`0x40000000` (value `0x4c545850`) and a writable scratch register at
`0x40000004` (reset value `0x12345678`).

## Linux driver and benchmark tools

The Rust kernel module and Linux tools live in the standalone
`litex-parallella` repository. For the shared build host checkout, use
`/data/fpga/litex-parallella`. Build the `parallella` Rust CLI using the instructions in that repository.
Its `elink-driver/` directory contains the kernel module.

## Enable Epiphany eLink

Check out the OH source used by the Parallella FPGA reference design.

```sh
git clone https://github.com/olajep/oh.git parallella-oh
git -C parallella-oh checkout 17d11ce13c4a27101b993ad01dbb0fe27614d2ba
python -m litex_boards.targets.adapteva_parallella --variant z7010 --build \
    --elink-source parallella-oh --output-dir build/parallella-elink
```

The design uses the board's 100 MHz PS FCLK0. GP0 continues to serve the LiteX
CSRs. GP1 serves the eLink control registers at `0x810f0200` and the Epiphany
address space beginning at `0x80800000`. Host MMIO can access Epiphany cores.
Epiphany-initiated AXI access to PS memory is disabled.

On the Parallella Linux image, stop PL users and program the generated
`parallella.bit.bin` with `sudo parallella-fpga-load parallella.bit.bin`.
Use `sudo parallella control test` to verify a 32-bit read/write
round trip to the idle Epiphany core at row 32, column 8. The test restores
the original SRAM word. Run the test before starting any Epiphany program.

The GP0 status CSR at `0x40000008` reports RX ready in bit 0 and Epiphany
out of reset in bit 1. The smoke test requires both bits before accessing GP1.

The diagnostic CSR at `0x4000000c` reports RX PLL lock in bit 0, IDELAY ready
in bit 1, and a Gray-coded recovered RX clock edge counter in bits 25:2. The eLink build
also connects PS I2C0 via EMIO to the board's power controller.

The archived board net names use the Epiphany perspective. The LiteX
resources follow the FPGA port directions in the working Parabuntu design.
The FPGA receives on K17/K18 and transmits on F16/F17. CCLK remains on
H16/H17 and Epiphany reset remains on G14.

On the Zynq-7010, Linux FPGA Manager loaded the corrected design on a running
Debian kernel. RX locked, Linux read core ID `0x808`, and two SRAM write/read
patterns passed at `0x80807ffc`. The test restored the original SRAM word.

## Benchmark eLink DMA

Add `--with-elink-dma` to the eLink build command and load the resulting PCAP
binary with `parallella-fpga-load`. The DMA engine copies 1 to 4096 32-bit words
between FPGA staging RAM at `0x40004000` and the upper 16 KiB of local SRAM
on core `0x808` at `0x80804000`. It shares the eLink AXI slave with GP1.
The engine uses single-word AXI transactions and does not access PS DDR.

Set the word count at `0x40000014`, then write 1 to `0x40000010` to read from
the core or 3 to write to it. Status at `0x40000018` reports busy in bit 0,
error in bit 1, and idle in bit 2. Serialize access to the staging buffer and
avoid accessing the target SRAM concurrently. Use an idle Epiphany core.

Run `sudo parallella bench staging`. The benchmark checks each DMA round trip and restores the original
core SRAM contents. It reports command-to-completion and host rates. The
host write rate includes filling staging RAM. The host read rate includes
reading and checking the staging RAM contents.

## DMA between DDR and Epiphany SRAM

Build with `--with-elink-hp-dma --vivado-route-directive Explore` in place of
`--with-elink-dma`. This variant uses the boot-configured 64-bit HP0 port.
The HP0 engine issues up to sixteen 64-bit beats per burst. A 32-entry
FIFO overlaps DDR bursts with eLink packets carrying 64-bit payloads.
The DMA frontend allows sixteen tagged read requests in flight and retires
responses in order. A final 32-bit word uses a 32-bit packet. GP1 keeps its
32-bit MMIO frontend. The Rust driver uses the same coherent DDR buffer ABI.

Build the module in `elink-driver` with the same Rust-enabled kernel
build tree, architecture, and toolchain used for the running kernel. Load the
HP0 bitstream first, then insert `parallella_elink_hp.ko`. Close the device and
remove the module before changing bitstreams.

The root-only `/dev/parallella-elink-hp` device provides one exclusive
16 KiB coherent DDR allocation, mapped with `mmap` at offset zero. The
`_IOW('E', 1, uint32_t)` and `_IOW('E', 2, uint32_t)` ioctls take a byte
count and transfer to and from core `0x808` SRAM at `0x80804000`.
Keep the Epiphany core idle during the benchmark.

Run `sudo parallella bench mapped`. The
host rates include filling the mapped DDR buffer for writes and checking
it for reads. The test independently checks Epiphany SRAM over GP1 and
restores the original contents outside the timed interval.

For CPU consumption of read data, `_IOW('E', 3, uint32_t[2])` accepts a
byte count followed by an ARM userspace destination address. The driver
DMAs into private cacheable DDR pages, synchronizes DMA ownership, and
copies the result into the caller's buffer. The coherent mmap and existing
ioctls remain available. The benchmark defaults to the cacheable mmap path below.
Use `bench copy` for the copy ioctl or `bench coherent` for the original mmap path.
The read ioctl rate includes any cache maintenance and copy in that ioctl.

Map 16 KiB at byte offset `0x4000` using `PROT_READ` and `MAP_SHARED`.
Then pass a pointer to the byte count to `_IOW('E', 4, uint32_t)`.
The driver synchronizes the cached pages for HP0 before submission and for
the CPU after completion. Read the mapping after the ioctl returns
successfully and finish consuming it before issuing another cached read.
The next cached read replaces the data. The mapping is read-only.

For double-buffered reads, map two 16 KiB read-only shared slots at offsets
`0x4000` and `0x8000`. Submit a read with `_IOW('E', 5, uint32_t[2])`,
passing the slot number (0 or 1) and byte count. Wait with
`_IOW('E', 6, uint32_t)`, passing the pending slot number. The driver
synchronizes that slot for the CPU before wait returns successfully.
Keep access to a slot outside its submit-to-wait interval. Finish consuming
a slot before submitting it again. A read to the other slot can run while
the CPU consumes the completed slot. Only one transfer can be in flight.

Run `sudo parallella bench double` for double-buffering or
`sudo parallella bench single` for a serial baseline using the same ioctls. Both modes time read
submission, completion and full data verification. They prepare and
restore the SRAM source outside the timed intervals.

HP0 accepts up to four outstanding DDR write bursts. Read completion
waits for all write responses. The last Epiphany-to-DDR transfer leaves
these counters at offsets from the LiteX CSR base `0x40000000`.
Read them after completion and before submitting another read.

| Offset | Counter |
| --- | --- |
| 0x20 | Active read cycles |
| 0x24 | Cycles waiting for the next eLink response to retire |
| 0x28 | Cycles when a ready response could not enter the DDR FIFO |
| 0x2c | Cycles with HP0 write address valid and not ready |
| 0x30 | Cycles with HP0 write data valid and not ready |
| 0x34 | Cycles waiting for write responses after the final data beat, excluding response handshakes |
| 0x38 | Peak accepted write bursts awaiting responses |

Cycle counts are at 100 MHz and stall categories can overlap.

In-order eLink replies can bypass the reorder buffer into the DDR FIFO.
Retiring a reply returns an outstanding-read credit in the same cycle.
Out-of-order replies still use the tagged reorder buffer.

| Offset | Additional read counter |
| --- | --- |
| 0x3c | Cycles blocked by transmit packet backpressure |
| 0x40 | Cycles at the outstanding-read limit with requests left to issue |
| 0x44 | Cycles with a read outstanding and no response arriving |
| 0x48 | Accepted responses arriving ahead of the next tag to retire |

Run `sudo parallella bench push` to use core 0x808 DMA0.
The Rust driver arms the selected cacheable slot with
`_IOW('E', 7, uint32_t[2])` using the same slot and byte count layout as
the pull submit ioctl. Push lengths must be multiples of eight bytes.
The benchmark then starts DMA0 using a descriptor in local SRAM.
The FPGA accepts sequential 64-bit writes starting at eLink address
`0x8e000000` and writes them into the armed DDR buffer through HP0.
The destination on the eLink packet never becomes a PS DDR address.
The existing wait ioctl synchronizes the cache after all HP0 writes complete.
The benchmark requires an idle core and idle DMA channels, and restores
the descriptor and source SRAM after testing.

## External DDR for Epiphany programs

Build the HP0 target with `--with-elink-hp-dma --with-elink-ddr`.
The optional HP1 path translates eLink addresses `0x8e000000–0x8fffffff`
to the Zynq DDR carve-out at `0x3e000000–0x3fffffff`. Use the Parallella
Linux device tree with System RAM ending at `0x3dffffff`.

The GP0 CSR at offset `0x4c` reports the capability signature `0x44445231`.
Offset `0x50`, bit 0, enables the external DDR path. The path starts disabled.
The `parallella run` command checks the running memory map, loads the ELF,
then enables the path before starting the workgroup. While enabled, incoming
writes in the DDR window go to HP1. `parallella control reset` disables this
route so the existing HP0 push benchmark can use the same eLink address.
