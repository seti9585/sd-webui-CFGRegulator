"""sd-webui-CFGRegulator — public API re-exports.

The algorithm lives in .core; this package exposes only the entry points the
Script layer needs.
"""

from sd_webui_cfg_regulator.core import (
    MARKER,
    apply_sentinel,
    remove_sentinel_patches,
    apply_regulator,
    remove_regulator_patches,
    set_runtime,
    is_enabled,
)

__all__ = [
    "MARKER",
    "apply_sentinel",
    "remove_sentinel_patches",
    "apply_regulator",
    "remove_regulator_patches",
    "set_runtime",
    "is_enabled",
]
