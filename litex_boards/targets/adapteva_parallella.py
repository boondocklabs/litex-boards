#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause

from hashlib import sha256
from importlib import import_module, util
from pathlib import Path
import sys

from migen import Cat, ClockDomainsRenamer, ClockSignal, Instance, Memory, Module, Record, Signal

from litex.build.parser import LiteXArgumentParser
from litex.soc.cores.cpu.zynq7000.core import Zynq7000
from litex.soc.interconnect import axi, csr_bus
from litex.soc.interconnect.csr import CSRStatus, CSRStorage
from litex_boards.platforms import adapteva_parallella


# Epiphany eLink -----------------------------------------------------------------------------------

def load_elink_gateware(source):
    if source is None:
        try:
            return import_module("litex_parallella")
        except ModuleNotFoundError as error:
            if error.name != "litex_parallella":
                raise
            raise ValueError(
                "Install the litex-parallella package or pass --elink-source with its checkout path."
            ) from error

    entry = Path(source).resolve() / "gateware" / "litex_parallella" / "__init__.py"
    if not entry.is_file():
        raise ValueError(f"Expected a litex-parallella checkout at {source}.")
    # Give each checkout its own package name so an installed version or
    # another checkout cannot override an explicit source selection.
    name = "_litex_parallella_" + sha256(bytes(entry)).hexdigest()
    if name not in sys.modules:
        spec = util.spec_from_file_location(name, entry)
        package = util.module_from_spec(spec)
        sys.modules[name] = package
        try:
            spec.loader.exec_module(package)
        except BaseException:
            for imported in list(sys.modules):
                if imported == name or imported.startswith(name + "."):
                    del sys.modules[imported]
            raise
    return sys.modules[name]


def add_axi_acp_slave(ps):
    bus = axi.AXIInterface(data_width=64, address_width=32, id_width=3, version="axi3",
                           clock_domain="ps7", aw_user_width=5, ar_user_width=5)
    ps.add_ps7_config({
        "PCW_USE_S_AXI_ACP": 1,
        "PCW_USE_DEFAULT_ACP_USER_VAL": 0,
        "PCW_S_AXI_ACP_FREQMHZ": 100,
    })
    ps.cpu_params["i_S_AXI_ACP_ACLK"] = ClockSignal("ps7")
    for name, inputs, outputs in (
        ("aw", "valid addr burst len size id lock prot cache qos user", "ready"),
        ("w",  "valid last id data strb", "ready"),
        ("b",  "ready", "valid id resp"),
        ("ar", "valid addr burst len size id lock prot cache qos user", "ready"),
        ("r",  "ready", "valid last id resp data"),
    ):
        channel = getattr(bus, name)
        for direction, fields in (("i", inputs), ("o", outputs)):
            for field in fields.split():
                ps.cpu_params[f"{direction}_S_AXI_ACP_{name.upper()}{field.upper()}"] = getattr(channel, field)
    return bus


# PS GP0 to CSR smoke test -------------------------------------------------------------------------

class BaseSoC(Module):
    """PS-hosted LiteX CSRs at 0x40000000, using the board bootloader's PS setup."""

    def __init__(self, variant="z7010", toolchain="vivado", elink_source=None, build_dir="build", with_elink_dma=False, with_elink_hp_dma=False, with_elink_ddr=False, with_elink=False, elink_tx_frequency=400, with_elink_acp_dma=False):
        elink_enabled = with_elink or elink_source is not None
        with_ddr_dma = with_elink_hp_dma or with_elink_acp_dma
        if with_elink_ddr and not with_ddr_dma:
            raise ValueError("--with-elink-ddr requires --with-elink-hp-dma or --with-elink-acp-dma.")
        if (with_elink_dma or with_ddr_dma) and not elink_enabled:
            raise ValueError("eLink DMA requires --with-elink or --elink-source.")
        elink_gateware = load_elink_gateware(elink_source) if elink_enabled else None

        self.platform = platform = adapteva_parallella.Platform(variant=variant, toolchain=toolchain)
        self.submodules.ps = ps = Zynq7000(platform, "standard")
        # This port is absent from the PS7 IP in Vivado 2017.2.
        ps.cpu_params.pop("i_USB0_VBUS_PWRFAULT", None)
        ps.set_ps7(name="parallella_ps", config={
            "PCW_EN_CLK0_PORT": 1,
            "PCW_EN_RST0_PORT": 1,
            "PCW_FPGA0_PERIPHERAL_FREQMHZ": 100,
        })

        # Reserve HP0 when the independent external DDR aperture uses HP1.
        hp = ps.add_axi_hp_slave(data_width=64, clock_freq=100e6) if with_elink_hp_dma or with_elink_ddr else None
        dma_port = add_axi_acp_slave(ps) if with_elink_acp_dma else hp
        external = ps.add_axi_hp_slave(data_width=64, clock_freq=100e6) if with_elink_ddr else None
        external_enable = CSRStorage(1, name="external_enable") if with_elink_ddr else None
        if elink_gateware is not None:
            # PS I2C0 reaches the board's VDD_DSP regulator through PL.
            ps.add_ps7_config({
                "PCW_I2C0_PERIPHERAL_ENABLE": 1,
                "PCW_I2C0_I2C0_IO": "EMIO",
                "PCW_I2C0_RESET_ENABLE": 0,
            })
            pads = platform.request("ps_i2c")
            for line in ("scl", "sda"):
                drive, sample, tristate = Signal(), Signal(), Signal()
                self.specials += Instance("IOBUF", i_I=drive, o_O=sample,
                                          i_T=tristate, io_IO=getattr(pads, line))
                port = f"I2C0_{line.upper()}"
                ps.cpu_params.update({
                    f"i_{port}_I": sample,
                    f"o_{port}_O": drive,
                    f"o_{port}_T": tristate,
                })
            gp1 = ps.add_axi_gp_master()
            link = gp1
            if with_elink_dma:
                link = axi.AXIInterface(data_width=32, address_width=32, id_width=12, version="axi3")
                dma_bus = axi.AXIInterface(data_width=32, address_width=32, id_width=12, version="axi3")
                self.submodules += ClockDomainsRenamer("ps7")(axi.AXIArbiter([gp1, dma_bus], link))
            packet_dma = None
            if with_ddr_dma:
                packet_dma = Record([
                    ("write", 1), ("tx", [("valid", 1), ("ready", 1), ("packet", 104)]),
                    ("rx", [("valid", 1), ("ready", 1), ("packet", 104)]),
                    ("push", [("valid", 1), ("ready", 1), ("packet", 104)]),
                ])
            self.submodules.elink = elink_gateware.EpiphanyELink(
                platform, link, packet_dma, external,
                external_enable.storage if with_elink_ddr else None, elink_tx_frequency,
            )

        lite = axi.AXILiteInterface(data_width=32, address_width=32)
        csr = csr_bus.Interface(data_width=32, address_width=14, alignment=32)
        ident = CSRStatus(32, name="ident")
        scratch = CSRStorage(32, name="scratch", reset=0x12345678)
        self.comb += ident.status.eq(0x4c545850)
        self.submodules += ClockDomainsRenamer("ps7")(axi.AXI2AXILite(ps.pbus, lite))
        csr_lite = lite
        if with_elink_dma:
            csr_lite = axi.AXILiteInterface(data_width=32, address_width=32)
            sram = axi.AXILiteInterface(data_width=32, address_width=32)
            memory = Memory(32, 4096, name="elink_dma_ram")
            self.submodules += ClockDomainsRenamer("ps7")(axi.AXILiteDecoder(lite, [
                (lambda addr: addr[12:] != (0x40004000 >> 14), csr_lite),
                (lambda addr: addr[12:] == (0x40004000 >> 14), sram),
            ]))
            self.submodules += ClockDomainsRenamer("ps7")(axi.AXILiteSRAM(memory, bus=sram))
            ram_port = memory.get_port(write_capable=True, we_granularity=8, clock_domain="ps7")
            self.specials += ram_port
            self.submodules.dma = ClockDomainsRenamer("ps7")(elink_gateware.ELinkDMA(dma_bus, ram_port))
        if with_ddr_dma:
            self.submodules.dma = ClockDomainsRenamer("ps7")(
                elink_gateware.ELinkHPDMA(packet_dma, dma_port, with_elink_acp_dma)
            )
        self.submodules += ClockDomainsRenamer("ps7")(axi.AXILite2CSR(csr_lite, csr))
        registers = [ident, scratch]
        if elink_gateware is not None:
            status = CSRStatus(32, name="elink_status")
            self.comb += status.status.eq(Cat(self.elink.active, self.elink.chip_nreset))
            diag = CSRStatus(32, name="elink_diagnostics")
            self.comb += diag.status.eq(self.elink.rx_diagnostics)
            registers.extend((status, diag))
        if with_elink_dma or with_ddr_dma:
            registers.extend((self.dma.command, self.dma.words, self.dma.status))
        if with_ddr_dma:
            registers.extend([self.dma.base, *self.dma.counters])
        if with_elink_ddr:
            signature = CSRStatus(32, name="external_ddr_signature")
            self.comb += signature.status.eq(0x44445231)
            registers.extend((signature, external_enable))
        if with_elink_acp_dma:
            if not with_elink_ddr:
                registers.extend((CSRStatus(32, name="external_ddr_signature"),
                                  CSRStatus(32, name="external_enable")))
            signature = CSRStatus(32, name="dma_coherent_signature")
            self.comb += signature.status.eq(0x41435031)
            registers.append(signature)
        self.submodules += ClockDomainsRenamer("ps7")(csr_bus.CSRBank(registers, bus=csr))


# Build --------------------------------------------------------------------------------------------

def main():
    parser = LiteXArgumentParser(platform=adapteva_parallella.Platform,
                                 description="PS-hosted LiteX CSR test on Adapteva Parallella.")
    parser.add_target_argument("--variant", default="z7010", choices=("z7010", "z7020"),
                               help="Select the Zynq device on the board.")
    parser.add_target_argument("--elink-source", type=Path,
                               help="Enable eLink from a local litex-parallella checkout.")
    dma_options = parser.target_group.add_mutually_exclusive_group()
    dma_options.add_argument("--with-elink-hp-dma", action="store_true", help="Add the HP0 DDR DMA engine.")
    dma_options.add_argument("--with-elink-acp-dma", action="store_true", help="Add the cache-coherent ACP DDR DMA engine.")
    dma_options.add_argument("--with-elink-dma", action="store_true", help="Add the SRAM staging DMA engine.")
    parser.add_target_argument("--with-elink-ddr", action="store_true",
                               help="Add bounded Epiphany access to reserved DDR through HP1.")
    parser.add_target_argument("--with-elink", action="store_true",
                               help="Enable eLink from the installed litex-parallella package.")
    parser.add_target_argument("--elink-tx-frequency", type=int, choices=(300, 400), default=400,
                               help="FPGA eLink TX clock in MHz; RX remains at 300 MHz.")
    args = parser.parse_args()
    if args.load:
        parser.error("Program the bitstream from Linux with parallella-fpga-load.")
    if args.build:
        builder_args = parser.builder_argdict
        build_dir = builder_args["output_dir"] or f"build/parallella-{args.variant}"
        try:
            soc = BaseSoC(
                variant=args.variant, toolchain=args.toolchain, elink_source=args.elink_source,
                build_dir=build_dir, with_elink_dma=args.with_elink_dma,
                with_elink_hp_dma=args.with_elink_hp_dma, with_elink_ddr=args.with_elink_ddr,
                with_elink=args.with_elink, elink_tx_frequency=args.elink_tx_frequency,
                with_elink_acp_dma=args.with_elink_acp_dma,
            )
        except ValueError as error:
            parser.error(str(error))
        soc.platform.build(soc, build_name="parallella", run=builder_args["compile_gateware"],
                           build_dir=build_dir,
                           **parser.toolchain_argdict)


if __name__ == "__main__":
    main()
