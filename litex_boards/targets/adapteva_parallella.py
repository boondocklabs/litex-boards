#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause

from pathlib import Path

from migen import Array, Record, Mux, FSM, If, Memory, NextState, NextValue, Signal, Cat, ClockDomainsRenamer, ClockSignal, Constant, Instance, Module, ResetSignal

from litex.build.parser import LiteXArgumentParser
from litex.soc.cores.cpu.zynq7000.core import Zynq7000
from litex.soc.interconnect import axi, csr_bus, stream
from litex.soc.interconnect.csr import CSRStatus, CSRStorage
from litex_boards.platforms import adapteva_parallella


# Epiphany eLink -----------------------------------------------------------------------------------

from litex_boards.cores.epiphany_elink import EpiphanyELink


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


# eLink DMA ----------------------------------------------------------------------------------------

class ELinkDMA(Module):
    """Copy between a host-mapped staging RAM and core 0x808 local SRAM."""

    def __init__(self, link, ram):
        self.command = CSRStorage(2, name="dma_command")
        self.words = CSRStorage(13, name="dma_words")
        self.status = CSRStatus(3, name="dma_status")
        index = Signal(12)
        remaining = Signal(13)
        to_core = Signal()
        error = Signal()
        data = Signal(32)
        address = Signal(32)
        self.comb += [
            ram.adr.eq(index), ram.dat_w.eq(link.r.data),
            address.eq(0x80804000 + (index << 2)),
            link.aw.addr.eq(address), link.ar.addr.eq(address),
            link.aw.size.eq(2), link.ar.size.eq(2),
            link.aw.burst.eq(1), link.ar.burst.eq(1),
            link.w.data.eq(data), link.w.strb.eq(15), link.w.last.eq(1),
        ]
        self.submodules.fsm = fsm = FSM(reset_state="IDLE")
        self.comb += self.status.status.eq(Cat(~fsm.ongoing("IDLE"), error, fsm.ongoing("IDLE")))
        fsm.act("IDLE",
            If(self.command.re & self.command.storage[0],
                NextValue(error, (self.words.storage == 0) | (self.words.storage > 4096)),
                If((self.words.storage != 0) & (self.words.storage <= 4096),
                    NextValue(index, 0), NextValue(remaining, self.words.storage),
                    NextValue(to_core, self.command.storage[1]),
                    If(self.command.storage[1], NextState("RAM")).Else(NextState("AR"))
                )
            )
        )
        fsm.act("RAM", NextState("LATCH"))
        fsm.act("LATCH", NextValue(data, ram.dat_r), NextState("AW"))
        fsm.act("AW", link.aw.valid.eq(1), If(link.aw.ready, NextState("W")))
        fsm.act("W", link.w.valid.eq(1), If(link.w.ready, NextState("B")))
        fsm.act("B", link.b.ready.eq(1),
            If(link.b.valid,
                If(link.b.resp != 0, NextValue(error, 1), NextState("IDLE"))
                .Else(NextState("NEXT"))
            )
        )
        fsm.act("AR", link.ar.valid.eq(1), If(link.ar.ready, NextState("R")))
        fsm.act("R", link.r.ready.eq(1),
            If(link.r.valid,
                If(link.r.resp != 0, NextValue(error, 1), NextState("IDLE"))
                .Else(ram.we.eq(15), NextState("NEXT"))
            )
        )
        fsm.act("NEXT",
            If(remaining == 1, NextState("IDLE")).Else(
                NextValue(index, index + 1), NextValue(remaining, remaining - 1),
                If(to_core, NextState("RAM")).Else(NextState("AR"))
            )
        )


class ELinkHPDMA(Module):
    """Overlap 64-bit DDR bursts with tagged eLink transfers through a FIFO."""

    def __init__(self, link, hp, coherent=False):
        self.command = CSRStorage(3, name="dma_command")
        self.words = CSRStorage(13, name="dma_words")
        self.status = CSRStatus(3, name="dma_status")
        self.base = CSRStorage(32, name="dma_base")

        self.counters = [
            CSRStatus(32, name=name) for name in (
                "dma_read_cycles", "dma_elink_wait", "dma_fifo_full",
                "dma_hp_aw_wait", "dma_hp_w_wait", "dma_hp_b_drain",
                "dma_hp_peak_writes",
                "dma_link_tx_wait", "dma_link_window_full",
                "dma_link_rx_gap", "dma_link_out_of_order",
            )
        ]

        active = Signal()
        to_core = Signal()
        push = Signal()
        push_expected = Signal()
        push_take = Signal()
        words = Signal(13)
        base = Signal(32)
        valid = Signal()
        start = Signal()
        error = Signal()
        ddr_error = Signal()
        link_error = Signal()
        issued = Signal(12)
        retired = Signal(12)
        total = Signal(12)
        window = 16
        slot_bits = (window - 1).bit_length()
        slots = Array(Signal(64) for _ in range(window))
        present = Array(Signal() for _ in range(window))
        rx_tag = Signal(12)
        rx_slot = Signal(slot_bits)
        retire_slot = Signal(slot_bits)
        rx_fire = Signal()
        rx_expected = Signal()
        head_valid = Signal()
        bypass = Signal()
        read_pop = Signal()
        write_pop = Signal()
        tx_fire = Signal()
        short_word = Signal()
        link_done = Signal()
        return_address = Signal(32)
        ddr_remaining = Signal(12)
        link_address = Signal(32)

        # The address, data and response channels advance independently.
        # All bursts use ID zero, so data and completions remain in order.
        write_index = Signal(12)
        addresses_left = Signal(12)
        write_burst = Signal(5)
        write_beats = 4 if coherent else 16
        burst_offset = Signal(max=write_beats)
        split_tail = Signal()
        data_pending = Signal(3)
        responses_pending = Signal(3)
        aw_fire = Signal()
        w_last = Signal()
        b_fire = Signal()
        writing = Signal()
        write_limit = 4

        read_index = Signal(12)
        reads_left = Signal(12)
        read_burst = Signal(5)
        read_offset = Signal(4)
        reads_pending = Signal(3)
        ar_fire = Signal()
        r_last = Signal()
        reading = Signal()
        read_limit = 4

        self.submodules.queue = queue = stream.SyncFIFO([("data", 64)], 32, buffered=True)
        self.submodules.ddr_fsm = ddr = FSM(reset_state="IDLE")

        self.comb += [
            # A 128-byte aligned base keeps these bursts within 4 KiB pages.
            valid.eq((self.words.storage != 0) & (self.words.storage <= 4096)
                     & (self.base.storage[:7] == 0)
                     & (~self.command.storage[2] | (~self.command.storage[1] & ~self.words.storage[0]))),
            start.eq(~active & self.command.re & self.command.storage[0] & valid),
            self.status.status.eq(Cat(active, error | ddr_error | link_error, ~active)),
            hp.ar.addr.eq(base + (read_index << 3)), hp.aw.addr.eq(base + (write_index << 3)),
            read_burst.eq(Mux(reads_left > 16, 16, reads_left)),
            reading.eq(ddr.ongoing("READ")),
            hp.ar.valid.eq(reading & (reads_left != 0) & (reads_pending < read_limit)),
            hp.r.ready.eq(reading & (reads_pending != 0) & queue.sink.ready),
            ar_fire.eq(hp.ar.valid & hp.ar.ready),
            r_last.eq((read_offset == 15) | (ddr_remaining == 1)),
            write_burst.eq(Mux(addresses_left > write_beats, write_beats,
                Mux(coherent & words[0] & (addresses_left == 4), 3, addresses_left))),
            # A four-beat coherent ACP write requires every byte strobe. Split
            # a final four-beat burst with a 32-bit tail into three plus one.
            split_tail.eq(coherent & words[0] & (ddr_remaining == 2) & (burst_offset == 2)),
            writing.eq(ddr.ongoing("WRITE")),
            hp.aw.valid.eq(writing & (addresses_left != 0) & (responses_pending < write_limit)),
            hp.w.valid.eq(writing & (data_pending != 0) & queue.source.valid),
            hp.b.ready.eq(writing),
            aw_fire.eq(hp.aw.valid & hp.aw.ready),
            w_last.eq(hp.w.valid & hp.w.ready & hp.w.last),
            b_fire.eq(hp.b.valid & hp.b.ready),
            hp.ar.size.eq(3), hp.aw.size.eq(3),
            hp.ar.burst.eq(1), hp.aw.burst.eq(1),
            hp.ar.len.eq(read_burst - 1), hp.aw.len.eq(write_burst - 1),
            hp.w.data.eq(queue.source.data),
            hp.w.last.eq((burst_offset == write_beats - 1) | (ddr_remaining == 1) | split_tail),
            hp.w.strb.eq(Mux((ddr_remaining == 1) & words[0], 0x0f, 0xff)),
            total.eq((words + 1) >> 1),
            short_word.eq(words[0] & (issued == total - 1)),
            link_address.eq(0x80804000 + (issued << 3)),
            return_address.eq(0x810d8000 | (issued << 3)),
            link.write.eq(to_core),
            link.tx.valid.eq(active & ~push & ~link_done & (issued < total) &
                Mux(to_core, queue.source.valid, ((issued - retired < window) | read_pop))),
            link.tx.packet.eq(Cat(to_core, Mux(short_word, 2, 3), Constant(0, 5),
                link_address, Mux(to_core, queue.source.data[:32], 0),
                Mux(to_core, queue.source.data[32:], return_address))),
            tx_fire.eq(link.tx.valid & link.tx.ready),
            write_pop.eq(to_core & tx_fire),
            link.rx.ready.eq(1),
            rx_tag.eq(link.rx.packet[11:23]),
            rx_slot.eq(rx_tag[:slot_bits]),
            retire_slot.eq(retired[:slot_bits]),
            rx_fire.eq(link.rx.valid),
            rx_expected.eq(active & ~to_core & (rx_tag >= retired) & (rx_tag < issued)
                           & ~present[rx_slot]),
            # Feed an in-order response directly into the DDR queue.
            bypass.eq(rx_fire & rx_expected & (rx_tag == retired)),
            head_valid.eq(present[retire_slot] | bypass),
            read_pop.eq(active & ~push & ~to_core & head_valid & queue.sink.ready),
            # Accept only the next doubleword in the active 16 KiB push aperture.
            push_expected.eq(active & push & ~link_done & link.push.packet[0]
                & (link.push.packet[1:3] == 3)
                & (link.push.packet[8:40] == 0x8e000000 + (retired << 3))),
            link.push.ready.eq(~push_expected | queue.sink.ready),
            push_take.eq(link.push.valid & push_expected & queue.sink.ready),
            queue.sink.valid.eq(Mux(push, link.push.valid & push_expected, Mux(to_core, reading & (reads_pending != 0) & hp.r.valid,
                active & head_valid))),
            queue.sink.data.eq(Mux(push, link.push.packet[40:104], Mux(to_core, hp.r.data,
                Mux(bypass, link.rx.packet[40:104], slots[retire_slot])))),
            queue.source.ready.eq(Mux(to_core, write_pop, hp.w.valid & hp.w.ready)),
        ]
        if coherent:
            # AxUSER[0] and AxCACHE[1] select SCU snooping. Use the same
            # security domain as the Parallella bootloader's Linux handoff.
            self.comb += [
                hp.aw.user.eq(1), hp.ar.user.eq(1),
                hp.aw.cache.eq(0b1111), hp.ar.cache.eq(0b1111),
                hp.aw.prot.eq(0), hp.ar.prot.eq(0),
            ]
        self.sync += [
            If(~active & self.command.re & self.command.storage[0], error.eq(~valid)),
            If(start,
                active.eq(1), to_core.eq(self.command.storage[1]),
                words.eq(self.words.storage), base.eq(self.base.storage), push.eq(self.command.storage[2]),
            ).Elif(ddr.ongoing("DONE") & link_done,
                active.eq(0),
            ),
        ]

        ddr.act("IDLE",
            If(start,
                NextValue(ddr_error, 0),
                NextValue(ddr_remaining, (self.words.storage + 1) >> 1),
                If(self.command.storage[1], NextState("READ")).Else(NextState("WRITE")),
            )
        )
        ddr.act("READ",
            If(hp.r.valid & hp.r.ready,
                If((hp.r.resp != 0) | (hp.r.last != r_last), NextValue(ddr_error, 1)),
                NextValue(ddr_remaining, ddr_remaining - 1),
                If(ddr_remaining == 1, NextState("DONE")),
            )
        )
        ddr.act("WRITE",
            If(hp.w.valid & hp.w.ready, NextValue(ddr_remaining, ddr_remaining - 1)),
            If(b_fire & (hp.b.resp != 0), NextValue(ddr_error, 1)),
            If((ddr_remaining == 0) & (responses_pending == 0), NextState("DONE")),
        )

        # Issue addresses and retire ordered read beats independently. The
        # output FIFO can backpressure R while up to four addresses are pending.
        read_end = hp.r.valid & hp.r.ready & r_last
        self.sync += If(start,
            read_index.eq(0), reads_left.eq((self.words.storage + 1) >> 1),
            read_offset.eq(0), reads_pending.eq(0),
        ).Elif(reading,
            If(ar_fire, read_index.eq(read_index + read_burst),
               reads_left.eq(reads_left - read_burst)),
            If(hp.r.valid & hp.r.ready, read_offset.eq(read_offset + 1)),
            If(ar_fire != read_end,
               reads_pending.eq(Mux(ar_fire, reads_pending + 1, reads_pending - 1))),
        )

        self.sync += If(start,
            write_index.eq(0), addresses_left.eq((self.words.storage + 1) >> 1),
            burst_offset.eq(0), data_pending.eq(0), responses_pending.eq(0),
        ).Elif(writing,
            If(aw_fire, write_index.eq(write_index + write_burst),
               addresses_left.eq(addresses_left - write_burst)),
            If(hp.w.valid & hp.w.ready, burst_offset.eq(Mux(hp.w.last, 0, burst_offset + 1))),
            If(aw_fire != w_last, data_pending.eq(Mux(aw_fire, data_pending + 1, data_pending - 1))),
            If(aw_fire != b_fire,
               responses_pending.eq(Mux(aw_fire, responses_pending + 1, responses_pending - 1))),
        )

        # Snapshot the most recent read. Stall categories can overlap.
        for counter, condition in zip(self.counters[:6], (
            active,
            (retired != total) & ~head_valid,
            queue.sink.valid & ~queue.sink.ready,
            hp.aw.valid & ~hp.aw.ready,
            hp.w.valid & ~hp.w.ready,
            writing & (ddr_remaining == 0) & (responses_pending != 0) & ~b_fire,
        )):
            self.sync += If(start & ~self.command.storage[1], counter.status.eq(0)
            ).Elif(active & ~to_core & condition, counter.status.eq(counter.status + 1))
        peak = self.counters[6].status
        self.sync += If(start & ~self.command.storage[1], peak.eq(0)
        ).Elif(writing & aw_fire & ~b_fire & (responses_pending >= peak),
               peak.eq(responses_pending + 1))

        for counter, condition in zip(self.counters[7:], (
            link.tx.valid & ~link.tx.ready,
            (issued < total) & (issued - retired >= window),
            (issued != retired) & ~rx_fire,
            rx_fire & rx_expected & (rx_tag != retired),
        )):
            self.sync += If(start & ~self.command.storage[1], counter.status.eq(0)
            ).Elif(active & ~to_core & condition, counter.status.eq(counter.status + 1))

        ddr.act("DONE", If(link_done, NextState("IDLE")))

        self.sync += If(start,
            issued.eq(0), retired.eq(0), [slot.eq(0) for slot in present], link_done.eq(0), link_error.eq(0),
        ).Else(
            If(tx_fire,
                issued.eq(issued + 1),
                If(to_core & (issued == total - 1), link_done.eq(1)),
            ),
            If(rx_fire & active & ~to_core,
                If(rx_expected,
                    If(~(bypass & read_pop),
                        slots[rx_slot].eq(link.rx.packet[40:104]),
                        present[rx_slot].eq(1),
                    ),
                    If(~link.rx.packet[0] |
                       (link.rx.packet[1:3] != Mux(words[0] & (rx_tag == total - 1), 2, 3)),
                        link_error.eq(1)),
                ).Else(link_error.eq(1)),
            ),
            If(read_pop | push_take,
                present[retire_slot].eq(0),
                retired.eq(retired + 1),
                If(retired == total - 1, link_done.eq(1)),
            ),
        )


# PS GP0 to CSR smoke test -------------------------------------------------------------------------

class BaseSoC(Module):
    """PS-hosted LiteX CSRs at 0x40000000, using the board bootloader's PS setup."""

    def __init__(self, variant="z7010", toolchain="vivado", elink_source=None, build_dir="build", with_elink_dma=False, with_elink_hp_dma=False, with_elink_ddr=False, with_elink=False, elink_tx_frequency=400, with_elink_acp_dma=False):
        self.platform = platform = adapteva_parallella.Platform(variant=variant, toolchain=toolchain)
        self.submodules.ps = ps = Zynq7000(platform, "standard")
        # This port is absent from the PS7 IP in Vivado 2017.2.
        ps.cpu_params.pop("i_USB0_VBUS_PWRFAULT", None)
        ps.set_ps7(name="parallella_ps", config={
            "PCW_EN_CLK0_PORT": 1,
            "PCW_EN_RST0_PORT": 1,
            "PCW_FPGA0_PERIPHERAL_FREQMHZ": 100,
        })

        with_ddr_dma = with_elink_hp_dma or with_elink_acp_dma
        if with_elink_ddr and not with_ddr_dma:
            raise ValueError("--with-elink-ddr requires --with-elink-hp-dma or --with-elink-acp-dma.")
        # Reserve HP0 when the independent external DDR aperture uses HP1.
        hp = ps.add_axi_hp_slave(data_width=64, clock_freq=100e6) if with_elink_hp_dma or with_elink_ddr else None
        dma_port = add_axi_acp_slave(ps) if with_elink_acp_dma else hp
        external = ps.add_axi_hp_slave(data_width=64, clock_freq=100e6) if with_elink_ddr else None
        external_enable = CSRStorage(1, name="external_enable") if with_elink_ddr else None
        if (with_elink_dma or with_ddr_dma) and not (with_elink or elink_source):
            raise ValueError("--with-elink-dma requires --elink-source")
        if with_elink or elink_source is not None:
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
            self.submodules.elink = EpiphanyELink(platform, link, packet_dma,
                                                 external, external_enable.storage if with_elink_ddr else None, elink_tx_frequency)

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
            self.submodules.dma = ClockDomainsRenamer("ps7")(ELinkDMA(dma_bus, ram_port))
        if with_ddr_dma:
            self.submodules.dma = ClockDomainsRenamer("ps7")(ELinkHPDMA(packet_dma, dma_port, with_elink_acp_dma))
        self.submodules += ClockDomainsRenamer("ps7")(axi.AXILite2CSR(csr_lite, csr))
        registers = [ident, scratch]
        if with_elink or elink_source is not None:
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
    parser.add_target_argument("--elink-source", type=Path, help="Deprecated compatibility option; enables native eLink.")
    dma_options = parser.target_group.add_mutually_exclusive_group()
    dma_options.add_argument("--with-elink-hp-dma", action="store_true", help="Add the HP0 DDR DMA engine.")
    dma_options.add_argument("--with-elink-acp-dma", action="store_true", help="Add the cache-coherent ACP DDR DMA engine.")
    dma_options.add_argument("--with-elink-dma", action="store_true", help="Add the SRAM staging DMA engine.")
    parser.add_target_argument("--with-elink-ddr", action="store_true",
                               help="Add bounded Epiphany access to reserved DDR through HP1.")
    parser.add_target_argument("--with-elink", action="store_true", help="Add the native Migen eLink controller.")
    parser.add_target_argument("--elink-tx-frequency", type=int, choices=(300, 400), default=400,
                               help="FPGA eLink TX clock in MHz; RX remains at 300 MHz.")
    args = parser.parse_args()
    if args.load:
        parser.error("Program the bitstream from Linux with parallella-fpga-load.")
    if args.build:
        builder_args = parser.builder_argdict
        build_dir = builder_args["output_dir"] or f"build/parallella-{args.variant}"
        soc = BaseSoC(variant=args.variant, toolchain=args.toolchain, elink_source=args.elink_source, build_dir=build_dir, with_elink_dma=args.with_elink_dma, with_elink_hp_dma=args.with_elink_hp_dma, with_elink_ddr=args.with_elink_ddr, with_elink=args.with_elink, elink_tx_frequency=args.elink_tx_frequency, with_elink_acp_dma=args.with_elink_acp_dma)
        soc.platform.build(soc, build_name="parallella", run=builder_args["compile_gateware"],
                           build_dir=build_dir,
                           **parser.toolchain_argdict)


if __name__ == "__main__":
    main()
