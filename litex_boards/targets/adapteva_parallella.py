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

class EpiphanyELink(Module):
    """ARM-to-Epiphany MMIO via GP1 and the Parallella reference eLink RTL."""

    def __init__(self, platform, bus, source, build_dir, dma=None, external=None, external_enable=None):
        source = Path(source).resolve()
        root = source / "src"
        groups = ("common", "emesh", "emmu", "axi", "emailbox", "edma", "elink")
        if not (root / "elink/hdl/axi_elink.v").is_file():
            raise ValueError("--elink-source must point to the pinned Parallella OH checkout.")
        for group in groups:
            for filename in sorted((root / group / "hdl").glob("*.v")):
                if filename.name not in ("erx_clocks.v", "erx.v", "elink.v", "axi_elink.v"):
                    platform.add_source(str(filename), language="systemverilog")
        platform.add_verilog_include_path(str(root / "elink/hdl"))
        platform.toolchain.pre_synthesis_commands.append(
            "set_property verilog_define CFG_ASIC=0 [current_fileset]")
        generated = Path(build_dir).resolve()
        generated.mkdir(parents=True, exist_ok=True)
        fifo = generated / "fifo_async_104x32.xci"
        fifo.write_bytes((root / "xilibs/ip/fifo_async_104x32.xci").read_bytes())
        platform.add_ip(str(fifo))

        # IDELAYCTRL needs reset held until its reference clock is stable.
        clocks = (root / "elink/hdl/erx_clocks.v").read_text()
        clocks = clocks.replace(
            "assign idelay_reset =  (reset_state[2:0]==`RX_RESET_ALL);",
            "assign idelay_reset = (reset_state[2:0]==`RX_RESET_ALL) | ~pll_locked_sync;")
        # Count recovered RX clock edges.
        clocks = clocks.replace("// Outputs", "// Outputs\n   rx_diagnostics,", 1)
        clocks = clocks.replace("endmodule", """
   output [25:0] rx_diagnostics;
   reg [23:0] rx_count = 0;
   reg [23:0] rx_gray = 0;
   (* ASYNC_REG = "TRUE" *) reg [23:0] rx_gray_sync0, rx_gray_sync1;
   always @(posedge rx_lclk) begin
      rx_count <= rx_count + 1'b1;
      rx_gray <= rx_count ^ (rx_count >> 1);
   end
   always @(posedge sys_clk) begin
      rx_gray_sync0 <= rx_gray;
      rx_gray_sync1 <= rx_gray_sync0;
   end
   assign rx_diagnostics = {rx_gray_sync1, idelay_ready, pll_locked_sync};
endmodule""", 1)
        patched = generated / "parallella_erx_clocks.v"
        patched.write_text(clocks)
        platform.add_source(str(patched), language="systemverilog")
        for module, instance in (
            ("erx", "erx_clocks erx_clocks("),
            ("elink", "erx(.rx_active"),
            ("axi_elink", "   elink(\n"),
        ):
            rtl = (root / "elink/hdl" / f"{module}.v").read_text()
            rtl = rtl.replace("// Outputs", "// Outputs\n   rx_diagnostics,", 1)
            rtl = rtl.replace("endmodule", "output [25:0] rx_diagnostics;\nendmodule", 1)
            opening = instance.index("(") + 1
            rtl = rtl.replace(instance, instance[:opening] + ".rx_diagnostics(rx_diagnostics),"
                              + instance[opening:], 1)
            if module == "axi_elink" and dma is not None:
                rtl = self.add_dma_packet_ports(rtl, external is not None)
            patched = generated / f"parallella_{module}.v"
            patched.write_text(rtl)
            platform.add_source(str(patched), language="systemverilog")

        rx = platform.request("elink_rx")
        tx = platform.request("elink_tx")
        tx_wr_wait = platform.request("elink_tx_wr_wait")
        rx_wait = platform.request("elink_rx_wait")
        cclk = platform.request("epiphany_clk")
        platform.add_period_constraint(rx.clk_p, 3.333)
        platform.add_platform_command(
            "set_false_path -to [get_pins -hier -filter "
            "{{NAME =~ *rx_gray_sync0_reg*/D}}]")
        # These crossings drive asynchronous reset synchronizers.
        for path in (
            "erx/erx_fifo/rxwr_fifo/sync_reset",
            "erx/erx_clocks/rsync_io",
            "erx/erx_clocks/rsync_core",
        ):
            platform.add_platform_command(
                "set_false_path -to [get_pins axi_elink/elink/" + path + "/*/CLR]")
        self.active = Signal()
        self.rx_diagnostics = Signal(26)
        self.chip_nreset = Signal()
        self.comb += platform.request("epiphany_reset_n").eq(self.chip_nreset)
        ports = dict(
            o_elink_active=self.active,
            o_rx_diagnostics=self.rx_diagnostics,
            i_sys_clk=ClockSignal("ps7"),
            i_sys_nreset=~ResetSignal("ps7"),
            i_s_axi_aresetn=~ResetSignal("ps7"),
            # This target accepts host MMIO only. Keep the outbound AXI
            # master in reset so Epiphany cannot issue transactions into PS.
            i_m_axi_aresetn=0,
            i_m_axi_awready=0, i_m_axi_wready=0, i_m_axi_arready=0,
            i_m_axi_bid=Constant(0, 6), i_m_axi_bresp=Constant(0, 2), i_m_axi_bvalid=0,
            i_m_axi_rid=Constant(0, 6), i_m_axi_rdata=Constant(0, 64),
            i_m_axi_rresp=Constant(0, 2), i_m_axi_rlast=0, i_m_axi_rvalid=0,
            o_chip_nreset=self.chip_nreset,
            o_cclk_p=cclk.p, o_cclk_n=cclk.n,
            i_rxi_lclk_p=rx.clk_p, i_rxi_lclk_n=rx.clk_n,
            i_rxi_data_p=rx.data_p, i_rxi_data_n=rx.data_n,
            i_rxi_frame_p=rx.frame_p, i_rxi_frame_n=rx.frame_n,
            o_txo_lclk_p=tx.clk_p, o_txo_lclk_n=tx.clk_n,
            o_txo_data_p=tx.data_p, o_txo_data_n=tx.data_n,
            o_txo_frame_p=tx.frame_p, o_txo_frame_n=tx.frame_n,
            o_rxo_rd_wait_p=rx_wait.rd_p, o_rxo_rd_wait_n=rx_wait.rd_n,
            o_rxo_wr_wait_p=rx_wait.wr_p, o_rxo_wr_wait_n=rx_wait.wr_n,
            i_txi_rd_wait_p=platform.request("elink_tx_rd_wait"), i_txi_rd_wait_n=0,
            i_txi_wr_wait_p=tx_wr_wait.p, i_txi_wr_wait_n=tx_wr_wait.n,
        )
        for channel, fields in (
            ("aw", ("id", "addr", "burst", "cache", "lock", "len", "size", "prot", "qos", "valid")),
            ("ar", ("id", "addr", "burst", "cache", "lock", "len", "size", "prot", "qos", "valid")),
            ("w",  ("id", "data", "strb", "last", "valid")),
            ("b",  ("ready",)),
            ("r",  ("ready",)),
        ):
            for field in fields:
                signal = getattr(getattr(bus, channel), field)
                if field == "len":
                    signal = Cat(signal, Constant(0, 4))
                elif field == "lock":
                    signal = signal[0]
                ports[f"i_s_axi_{channel}{field}"] = signal
        for channel, fields in (
            ("aw", ("ready",)), ("ar", ("ready",)), ("w", ("ready",)),
            ("b", ("id", "resp", "valid")), ("r", ("id", "data", "last", "resp", "valid")),
        ):
            for field in fields:
                ports[f"o_s_axi_{channel}{field}"] = getattr(getattr(bus, channel), field)
        if dma is not None:
            ports.update(
                i_dma_tx_valid=dma.tx.valid, i_dma_tx_write=dma.write,
                i_dma_tx_packet=dma.tx.packet, o_dma_tx_ready=dma.tx.ready,
                o_dma_rx_valid=dma.rx.valid, o_dma_rx_packet=dma.rx.packet,
                i_dma_rx_ready=dma.rx.ready,
                o_dma_push_valid=dma.push.valid, o_dma_push_packet=dma.push.packet,
                i_dma_push_ready=dma.push.ready,
            )
        if external is not None:
            ports.update(i_external_enable=external_enable,
                         i_m_axi_aresetn=~ResetSignal("ps7"))
            for channel, outputs, inputs in (
                ("aw", ("id", "addr", "len", "size", "burst", "lock", "cache", "prot", "qos", "valid"), ("ready",)),
                ("ar", ("id", "addr", "len", "size", "burst", "lock", "cache", "prot", "qos", "valid"), ("ready",)),
                ("w", ("id", "data", "strb", "last", "valid"), ("ready",)),
                ("b", ("ready",), ("id", "resp", "valid")),
                ("r", ("ready",), ("id", "data", "last", "resp", "valid")),
            ):
                for direction, fields in (("o", outputs), ("i", inputs)):
                    for field in fields:
                        signal = getattr(getattr(external, channel), field)
                        if field == "len":
                            signal = Cat(signal, Signal(4))
                        elif field == "lock":
                            lock = Signal()
                            self.comb += signal.eq(lock)
                            signal = lock
                        ports[f"{direction}_m_axi_{channel}{field}"] = signal
        self.specials += Instance("axi_elink", **ports)

    @staticmethod
    def add_dma_packet_ports(rtl, external):
        # Interpose at the OH packet interface. The original esaxi instance
        # still services GP1, including register access and its own responses.
        rtl = rtl.replace("// Outputs", """dma_tx_valid, dma_tx_write, dma_tx_packet, dma_tx_ready,
   dma_rx_valid, dma_rx_packet, dma_rx_ready,
   dma_push_valid, dma_push_packet, dma_push_ready,
   // Outputs""", 1)
        rtl = rtl.replace("endmodule", """
   input dma_tx_valid, dma_tx_write, dma_rx_ready;
   input [103:0] dma_tx_packet;
   output dma_tx_ready, dma_rx_valid;
   output [103:0] dma_rx_packet;
   wire cpu_wr_access, cpu_rd_access, cpu_rr_wait;
   wire [103:0] cpu_wr_packet, cpu_rd_packet;
   input dma_push_ready;
   output dma_push_valid;
   output [103:0] dma_push_packet;
   assign dma_push_valid = rxwr_access;
   assign dma_push_packet = rxwr_packet;
   wire dma_response = rxrr_packet[23]; // destination bit 15, reserved for DMA
   assign dma_tx_ready = dma_tx_write ? !(cpu_wr_access | txwr_wait)
                                     : !(cpu_rd_access | txrd_wait);
   assign txwr_access = cpu_wr_access | (dma_tx_valid & dma_tx_write & dma_tx_ready);
   assign txrd_access = cpu_rd_access | (dma_tx_valid & !dma_tx_write & dma_tx_ready);
   assign txwr_packet = cpu_wr_access ? cpu_wr_packet : dma_tx_packet;
   assign txrd_packet = cpu_rd_access ? cpu_rd_packet : dma_tx_packet;
   assign rxrr_wait = dma_response ? !dma_rx_ready : cpu_rr_wait;
   assign dma_rx_valid = rxrr_access & dma_response;
   assign dma_rx_packet = rxrr_packet;
endmodule""", 1)
        start = rtl.index("   esaxi #")
        end = rtl.index("   /*emaxi", start)
        cpu = rtl[start:end]
        for original, replacement in (
            ("txwr_access", "cpu_wr_access"), ("txwr_packet", "cpu_wr_packet"),
            ("txrd_access", "cpu_rd_access"), ("txrd_packet", "cpu_rd_packet"),
            ("rxrr_wait", "cpu_rr_wait"),
        ):
            cpu = cpu.replace(original, replacement)
        cpu = cpu.replace("(rxrr_access)", "(rxrr_access & !dma_response)")
        master = rtl[end:].replace("(rxwr_wait)", "(external_wr_wait)", 1)
        master = master.replace("(rxwr_access)", "(rxwr_access & external_write)", 1)
        route = """
   wire external_wr_wait;
   wire external_write = 1'b0;
   assign rxwr_wait = external_write ? external_wr_wait : !dma_push_ready;
"""
        if external:
            # Both eMesh destinations are restricted to the 32 MiB DDR carve-out.
            # Replace the top seven address bits before emaxi forms AXI bursts.
            route = """
   input external_enable;
   wire external_wr_wait, external_rd_wait;
   wire external_write = external_enable && rxwr_packet[39:33] == 7'h47;
   wire external_read = external_enable && rxrd_packet[39:33] == 7'h47;
   wire [103:0] external_wr_packet = {rxwr_packet[103:40], 7'h1f, rxwr_packet[32:0]};
   wire [103:0] external_rd_packet = {rxrd_packet[103:40], 7'h1f, rxrd_packet[32:0]};
   assign rxwr_wait = external_write ? external_wr_wait : !dma_push_ready;
   assign rxrd_wait = external_read && external_rd_wait;
"""
            master = master.replace("(rxrd_wait)", "(external_rd_wait)", 1)
            master = master.replace("(rxrd_access)", "(rxrd_access & external_read)", 1)
            master = master.replace("(rxwr_packet[PW-1:0])", "(external_wr_packet)", 1)
            master = master.replace("(rxrd_packet[PW-1:0])", "(external_rd_packet)", 1)
            prefix = rtl[:start].replace("dma_push_valid, dma_push_packet, dma_push_ready,",
                              "dma_push_valid, dma_push_packet, dma_push_ready, external_enable,", 1)
            prefix = prefix.replace("assign dma_push_valid = rxwr_access;",
                              "assign dma_push_valid = rxwr_access & !external_write;", 1)
        else:
            prefix = rtl[:start]
        return prefix + cpu + route + master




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
    """Overlap 64-bit HP0 bursts with tagged eLink transfers through a FIFO."""

    def __init__(self, link, hp):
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
        ddr_index = Signal(12)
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
        beats_left = Signal(5)
        burst = Signal(5)
        ddr_address = Signal(32)
        link_address = Signal(32)

        # The address, data and response channels advance independently.
        # All bursts use ID zero, so data and completions remain in order.
        write_index = Signal(12)
        addresses_left = Signal(12)
        write_burst = Signal(5)
        burst_offset = Signal(4)
        data_pending = Signal(3)
        responses_pending = Signal(3)
        aw_fire = Signal()
        w_last = Signal()
        b_fire = Signal()
        writing = Signal()
        write_limit = 4

        self.submodules.queue = queue = stream.SyncFIFO([("data", 64)], 32, buffered=True)
        self.submodules.ddr_fsm = ddr = FSM(reset_state="IDLE")

        self.comb += [
            # A 128-byte aligned base and 16-beat bursts stay within 4 KiB pages.
            valid.eq((self.words.storage != 0) & (self.words.storage <= 4096)
                     & (self.base.storage[:7] == 0)
                     & (~self.command.storage[2] | (~self.command.storage[1] & ~self.words.storage[0]))),
            start.eq(~active & self.command.re & self.command.storage[0] & valid),
            self.status.status.eq(Cat(active, error | ddr_error | link_error, ~active)),
            burst.eq(Mux(ddr_remaining > 16, 16, ddr_remaining)),
            ddr_address.eq(base + (ddr_index << 3)),
            hp.ar.addr.eq(ddr_address), hp.aw.addr.eq(base + (write_index << 3)),
            write_burst.eq(Mux(addresses_left > 16, 16, addresses_left)),
            writing.eq(ddr.ongoing("WRITE")),
            hp.aw.valid.eq(writing & (addresses_left != 0) & (responses_pending < write_limit)),
            hp.w.valid.eq(writing & (data_pending != 0) & queue.source.valid),
            hp.b.ready.eq(writing),
            aw_fire.eq(hp.aw.valid & hp.aw.ready),
            w_last.eq(hp.w.valid & hp.w.ready & hp.w.last),
            b_fire.eq(hp.b.valid & hp.b.ready),
            hp.ar.size.eq(3), hp.aw.size.eq(3),
            hp.ar.burst.eq(1), hp.aw.burst.eq(1),
            hp.ar.len.eq(burst - 1), hp.aw.len.eq(write_burst - 1),
            hp.w.data.eq(queue.source.data), hp.w.last.eq((burst_offset == 15) | (ddr_remaining == 1)),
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
            queue.sink.valid.eq(Mux(push, link.push.valid & push_expected, Mux(to_core, ddr.ongoing("R") & hp.r.valid,
                active & head_valid))),
            queue.sink.data.eq(Mux(push, link.push.packet[40:104], Mux(to_core, hp.r.data,
                Mux(bypass, link.rx.packet[40:104], slots[retire_slot])))),
            queue.source.ready.eq(Mux(to_core, write_pop, hp.w.valid & hp.w.ready)),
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
                NextValue(ddr_index, 0), NextValue(ddr_error, 0),
                NextValue(ddr_remaining, (self.words.storage + 1) >> 1),
                If(self.command.storage[1], NextState("AR")).Else(NextState("WRITE")),
            )
        )
        ddr.act("AR", hp.ar.valid.eq(1),
            If(hp.ar.ready, NextValue(beats_left, burst), NextState("R")))
        ddr.act("R", hp.r.ready.eq(queue.sink.ready),
            If(hp.r.valid & queue.sink.ready,
                If((hp.r.resp != 0) | (hp.r.last != (beats_left == 1)), NextValue(ddr_error, 1)),
                NextValue(ddr_remaining, ddr_remaining - 1),
                NextValue(ddr_index, ddr_index + 1), NextValue(beats_left, beats_left - 1),
                If(ddr_remaining == 1, NextState("DONE"))
                .Elif(beats_left == 1, NextState("AR")),
            )
        )
        ddr.act("WRITE",
            If(hp.w.valid & hp.w.ready, NextValue(ddr_remaining, ddr_remaining - 1)),
            If(b_fire & (hp.b.resp != 0), NextValue(ddr_error, 1)),
            If((ddr_remaining == 0) & (responses_pending == 0), NextState("DONE")),
        )

        self.sync += If(start,
            write_index.eq(0), addresses_left.eq((self.words.storage + 1) >> 1),
            burst_offset.eq(0), data_pending.eq(0), responses_pending.eq(0),
        ).Elif(writing,
            If(aw_fire, write_index.eq(write_index + write_burst),
               addresses_left.eq(addresses_left - write_burst)),
            If(hp.w.valid & hp.w.ready, burst_offset.eq(burst_offset + 1)),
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

    def __init__(self, variant="z7010", toolchain="vivado", elink_source=None, build_dir="build", with_elink_dma=False, with_elink_hp_dma=False, with_elink_ddr=False):
        self.platform = platform = adapteva_parallella.Platform(variant=variant, toolchain=toolchain)
        self.submodules.ps = ps = Zynq7000(platform, "standard")
        # This port is absent from the PS7 IP in Vivado 2017.2.
        ps.cpu_params.pop("i_USB0_VBUS_PWRFAULT", None)
        ps.set_ps7(name="parallella_ps", config={
            "PCW_EN_CLK0_PORT": 1,
            "PCW_EN_RST0_PORT": 1,
            "PCW_FPGA0_PERIPHERAL_FREQMHZ": 100,
        })

        if with_elink_ddr and not with_elink_hp_dma:
            raise ValueError("--with-elink-ddr requires --with-elink-hp-dma.")
        hp = ps.add_axi_hp_slave(data_width=64, clock_freq=100e6) if with_elink_hp_dma else None
        external = ps.add_axi_hp_slave(data_width=64, clock_freq=100e6) if with_elink_ddr else None
        external_enable = CSRStorage(1, name="external_enable") if with_elink_ddr else None
        if (with_elink_dma or with_elink_hp_dma) and elink_source is None:
            raise ValueError("--with-elink-dma requires --elink-source")
        if elink_source is not None:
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
            if with_elink_hp_dma:
                packet_dma = Record([
                    ("write", 1), ("tx", [("valid", 1), ("ready", 1), ("packet", 104)]),
                    ("rx", [("valid", 1), ("ready", 1), ("packet", 104)]),
                    ("push", [("valid", 1), ("ready", 1), ("packet", 104)]),
                ])
            self.submodules.elink = EpiphanyELink(platform, link, elink_source, build_dir, packet_dma,
                                                 external, external_enable.storage if with_elink_ddr else None)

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
        if with_elink_hp_dma:
            self.submodules.dma = ClockDomainsRenamer("ps7")(ELinkHPDMA(packet_dma, hp))
        self.submodules += ClockDomainsRenamer("ps7")(axi.AXILite2CSR(csr_lite, csr))
        registers = [ident, scratch]
        if elink_source is not None:
            status = CSRStatus(32, name="elink_status")
            self.comb += status.status.eq(Cat(self.elink.active, self.elink.chip_nreset))
            diag = CSRStatus(32, name="elink_diagnostics")
            self.comb += diag.status.eq(self.elink.rx_diagnostics)
            registers.extend((status, diag))
        if with_elink_dma or with_elink_hp_dma:
            registers.extend((self.dma.command, self.dma.words, self.dma.status))
        if with_elink_hp_dma:
            registers.extend([self.dma.base, *self.dma.counters])
        if with_elink_ddr:
            signature = CSRStatus(32, name="external_ddr_signature")
            self.comb += signature.status.eq(0x44445231)
            registers.extend((signature, external_enable))
        self.submodules += ClockDomainsRenamer("ps7")(csr_bus.CSRBank(registers, bus=csr))


# Build --------------------------------------------------------------------------------------------

def main():
    parser = LiteXArgumentParser(platform=adapteva_parallella.Platform,
                                 description="PS-hosted LiteX CSR test on Adapteva Parallella.")
    parser.add_target_argument("--variant", default="z7010", choices=("z7010", "z7020"),
                               help="Select the Zynq device on the board.")
    parser.add_target_argument("--elink-source", type=Path, help="Path to the Parallella OH eLink RTL checkout.")
    dma_options = parser.target_group.add_mutually_exclusive_group()
    dma_options.add_argument("--with-elink-hp-dma", action="store_true", help="Add the HP0 DDR DMA engine.")
    dma_options.add_argument("--with-elink-dma", action="store_true", help="Add the SRAM staging DMA engine.")
    parser.add_target_argument("--with-elink-ddr", action="store_true",
                               help="Add bounded Epiphany access to reserved DDR through HP1.")
    args = parser.parse_args()
    if args.load:
        parser.error("Program the bitstream from Linux with parallella-fpga-load.")
    if args.build:
        builder_args = parser.builder_argdict
        build_dir = builder_args["output_dir"] or f"build/parallella-{args.variant}"
        soc = BaseSoC(variant=args.variant, toolchain=args.toolchain, elink_source=args.elink_source, build_dir=build_dir, with_elink_dma=args.with_elink_dma, with_elink_hp_dma=args.with_elink_hp_dma, with_elink_ddr=args.with_elink_ddr)
        soc.platform.build(soc, build_name="parallella", run=builder_args["compile_gateware"],
                           build_dir=build_dir,
                           **parser.toolchain_argdict)


if __name__ == "__main__":
    main()
