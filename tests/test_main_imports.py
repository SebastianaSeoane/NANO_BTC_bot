"""Smoke tests for main.py — verify imports and key wiring."""
from __future__ import annotations
import importlib
import sys


def test_main_imports_without_error():
    """Verify all imports in main.py resolve without runtime error."""
    # Remove cached module if present from a prior test run
    sys.modules.pop("main", None)
    try:
        import main as m
        assert hasattr(m, "main"), "main() coroutine missing"
    except SystemExit:
        # Normal — main.py calls asyncio.run at the bottom but we catch SystemExit
        pass


def test_bit_instrument_imported_in_main():
    """Verify BIT_INSTRUMENT is imported (not hardcoded 0.01) in main."""
    sys.modules.pop("main", None)
    try:
        import main as m  # noqa: F401
    except SystemExit:
        pass
    import main as m
    from instrument import BIT_INSTRUMENT
    # The module-level import must exist
    assert hasattr(m, "BIT_INSTRUMENT"), "BIT_INSTRUMENT not exported from main"
    assert m.BIT_INSTRUMENT is BIT_INSTRUMENT


def test_contract_manager_imported_in_main():
    """Verify ContractManager is imported and accessible from main."""
    sys.modules.pop("main", None)
    try:
        import main as m  # noqa: F401
    except SystemExit:
        pass
    import main as m
    from contract_manager import ContractManager
    assert hasattr(m, "ContractManager"), "ContractManager not exported from main"
    assert m.ContractManager is ContractManager


def test_no_hardcoded_contract_value_in_main_source():
    """Verify main.py no longer contains the old contract_value = 0.01 literal."""
    import os
    main_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "main.py")
    with open(main_path) as fh:
        source = fh.read()
    assert "contract_value = 0.01" not in source, (
        "Found hardcoded 'contract_value = 0.01' in main.py — should use BIT_INSTRUMENT.contract_size"
    )
    assert "contract_value" not in source, (
        "Found residual 'contract_value' variable in main.py"
    )


def test_no_intx_portfolio_uuid_in_main_source():
    """Verify the perpetual-specific intx_portfolio_uuid block was removed."""
    import os
    main_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "main.py")
    with open(main_path) as fh:
        source = fh.read()
    assert "intx_portfolio_uuid" not in source, (
        "Found 'intx_portfolio_uuid' in main.py — perpetual-specific code should be removed"
    )
