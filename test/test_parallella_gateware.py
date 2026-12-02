# SPDX-License-Identifier: BSD-2-Clause

import sys
from types import ModuleType

import pytest

from litex_boards.targets import adapteva_parallella as target


def test_board_without_elink_needs_no_optional_package(monkeypatch):
    def unexpected_import(source):
        pytest.fail("The CSR-only target must not import eLink gateware")

    monkeypatch.setattr(target, "load_elink_gateware", unexpected_import)
    assert not hasattr(target.BaseSoC(), "elink")


def test_explicit_checkout_overrides_installed_package(monkeypatch, tmp_path):
    installed = ModuleType("litex_parallella")
    monkeypatch.setitem(sys.modules, "litex_parallella", installed)
    assert target.load_elink_gateware(None) is installed

    for checkout in ("first", "second"):
        root = tmp_path / checkout
        package = root / "gateware" / "litex_parallella"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("from .elink import selected\n")
        (package / "elink.py").write_text(f"selected = {checkout!r}\n")
        assert target.load_elink_gateware(root).selected == checkout
    assert sys.modules["litex_parallella"] is installed


def test_missing_optional_package_explains_install(monkeypatch):
    def missing(name):
        raise ModuleNotFoundError(name=name)

    monkeypatch.setattr(target, "import_module", missing)
    with pytest.raises(ValueError, match="Install the litex-parallella package"):
        target.load_elink_gateware(None)


def test_invalid_checkout_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="Expected a litex-parallella checkout"):
        target.load_elink_gateware(tmp_path)
