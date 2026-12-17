import pytest

from migen import Instance

from litex_boards.platforms.gsd_orangecrab import Platform
from litex_boards.targets.gsd_orangecrab import BaseSoC, _CRGSDRAM


@pytest.mark.parametrize("sys_freq, init_freq, phase", [(75e6, 24e6, 90), (100e6, 25e6, 45)])
def test_direct_ddr_clock(sys_freq, init_freq, phase):
    platform = Platform(revision="0.2", device="85F")
    crg = _CRGSDRAM(platform, sys_freq, sdram_rate="1:4", sdram_cmd_gearing="x1")
    cells = [c for c in crg.get_fragment().specials if isinstance(c, Instance)]
    config = crg.pll.compute_config()
    assert config["clkfb"] == 0
    assert config["clko0_phase"] == 0
    assert config["clko0_freq"] == config["clko3_freq"] == 4*sys_freq
    assert config["clko1_freq"] == 2*sys_freq
    assert config["clko2_freq"] == init_freq
    assert config["clko3_phase"] == phase
    assert not any(c.of == "ECLKBRIDGECS" for c in cells)
    assert any(c.of == "ECLKSYNCB" and c.get_io("ECLKI") is crg.cd_sys4x_i.clk for c in cells)


@pytest.mark.parametrize("rate", ["1:2", "1:4"])
def test_default_ddr_clock_uses_bridge(rate):
    platform = Platform(revision="0.2", device="85F")
    crg = _CRGSDRAM(platform, 48e6, sdram_rate=rate)
    assert any(isinstance(c, Instance) and c.of == "ECLKBRIDGECS" for c in crg.get_fragment().specials)


@pytest.mark.parametrize("kwargs", [{}, dict(sdram_rate="1:4", integrated_main_ram_size=16384)])
def test_invalid_x1_configuration(kwargs):
    with pytest.raises(ValueError, match="x1 command gearing"):
        BaseSoC(sdram_cmd_gearing="x1", **kwargs)
