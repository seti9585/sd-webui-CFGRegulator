"""
sd-webui-CFGRegulator - Guidance-stack limiter for Forge-derived WebUIs
=======================================================================
Location : extensions/sd-webui-CFGRegulator/scripts/sd_webui_cfg_regulator.py

Two Script classes cooperate:

    SentinelScript  (sorting_priority 12.5)  records the plain CFG output
                                             before any guidance stack hook runs
    RegulatorScript (sorting_priority 16.0)  clamps the stack's accumulated
                                             correction after every hook has run

They must be separate classes because the two hooks sit at opposite ends of
the guidance stack: the sentinel ahead of TCFG (13.0), the regulator behind
everything else. The single Enable / k UI lives on the regulator; the sentinel
has no UI and only records state when the regulator is enabled.

Ordering note (v1.1): sorting_priority does NOT order the hooks on reForge -
it only orders the UI accordions, while hook registration runs in script LOAD
order (alphabetical by extension directory). Ordering is now enforced inside
sd_webui_cfg_regulator/core.py: the regulator is priority-inserted at 16.5 on
every backend, and the sentinel is inserted at the front of the pre-CFG list.
The sorting_priority values below are kept only so the accordions appear in a
sensible place.

Compatibility:
    reForge / Forge Classic / Forge Neo / Forge (all Forge / ldm_patched
    backends). A1111 has no sampler pre/post-CFG hooks and is not supported.
"""

import logging
import os
import sys
import traceback
from functools import partial
from typing import Any

# ---------------------------------------------------------------------------
# sys.path - ensure the extension root is importable (not guaranteed on all forks)
# ---------------------------------------------------------------------------
_EXT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _EXT_ROOT not in sys.path:
    sys.path.insert(0, _EXT_ROOT)
# ---------------------------------------------------------------------------

import gradio as gr
from modules import scripts, script_callbacks

from sd_webui_cfg_regulator import (
    apply_sentinel,
    apply_regulator,
    set_runtime,
    is_enabled,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Backend helpers
# ---------------------------------------------------------------------------

def _has_forge_backend(p) -> bool:
    """Return True if p uses the Forge (ldm_patched) backend."""
    return hasattr(p, "sd_model") and hasattr(p.sd_model, "forge_objects")


def _warn_no_forge(context: str = "") -> None:
    msg = (
        "[sd-webui-CFGRegulator] This extension requires the Forge backend "
        "(reForge / Forge Classic / Forge Neo / Forge). "
        "A1111 (AUTOMATIC1111) is not supported."
    )
    if context:
        msg += f" Context: {context}"
    logger.warning(msg)
    print(msg, file=sys.stderr)


# ---------------------------------------------------------------------------
# Sentinel Script - records the pristine base CFG output (no UI)
# ---------------------------------------------------------------------------

class CFGRegulatorSentinelScript(scripts.Script):
    """Head of the pair. Registers the sentinel hook before the guidance stack.

    The pre-CFG hook is inserted at the front of the list by core.py, so it
    sees a pristine conds_out no matter when this Script happens to run.
    """

    sorting_priority = 12.5

    def title(self) -> str:
        return "CFG Regulator (sentinel)"

    def show(self, is_img2img: bool):
        return scripts.AlwaysVisible

    def ui(self, is_img2img: bool):
        # No user-facing controls; this piece is driven by the regulator's
        # Enable flag, published via set_runtime() and read with is_enabled().
        return []

    def process_before_every_sampling(self, p, *args, **kwargs):
        # The regulator's process() has already published the enable flag by the
        # time this runs (process() for all Scripts precedes the
        # process_before_every_sampling phase), so we only register the sentinel
        # when the regulator is actually on. Nothing is added otherwise.
        if not is_enabled():
            return
        if not _has_forge_backend(p):
            return
        unet = p.sd_model.forge_objects.unet.clone()
        apply_sentinel(unet)
        p.sd_model.forge_objects.unet = unet
        logger.debug("[CFG Regulator] sentinel applied")


# ---------------------------------------------------------------------------
# Regulator Script - the Enable / k UI and the clamping hook
# ---------------------------------------------------------------------------

class CFGRegulatorScript(scripts.Script):
    """Tail of the pair. Clamps the stacked guidance correction.

    The post-CFG hook is priority-inserted at 16.5 by core.py, so it sees the
    fully-stacked output (including CFGNorm at 16.0) regardless of the order in
    which extensions are loaded.
    """

    sorting_priority = 16.5

    def title(self) -> str:
        return "CFG Regulator"

    def show(self, is_img2img: bool):
        return scripts.AlwaysVisible

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def ui(self, is_img2img: bool):
        with gr.Accordion(open=False, label=self.title()):
            gr.HTML(
                "<p><i>"
                "<b>Post-CFG</b>: Measures the total correction the guidance "
                "stack adds on top of plain CFG and hard-clamps it to "
                "<b>k &times;</b> the base CFG guidance magnitude.<br>"
                "Like an audio limiter &mdash; it does not seek an optimum, it "
                "just stops runaway. Covers the post-CFG chain (TCFG &hellip; "
                "MaHiRo / FreSca); NAG and Differential Diffusion are outside "
                "this path."
                "</i></p>"
            )
            enabled = gr.Checkbox(
                label="Enable CFG Regulator",
                value=False,
            )
            k = gr.Slider(
                label="Stack Correction Limit (k)",
                minimum=0.0,
                maximum=4.0,
                step=0.05,
                value=1.0,
                info=(
                    "Upper bound on the stack's correction, relative to the "
                    "base CFG push. k=1.0: the stack may add as much as the base "
                    "guidance (about 2x total). Lower clamps harder. k=0.0 forces "
                    "plain CFG."
                ),
            )
            # ui-config.json persists slider min/max/step by label and would
            # silently override these on startup; opt out so the code stays the
            # single source of truth for the range.
            k.do_not_save_to_config = True

        # Infotext round-trip (PNG Info -> Send to txt2img / img2img). The Enable
        # checkbox uses a callable so a missing key resolves to False (an image
        # generated WITHOUT the regulator must turn it OFF on paste); the metadata
        # itself is written in process().
        self.infotext_fields = [
            (enabled, lambda d: d.get("cfg_regulator", "") == "enabled"),
            (k, "cfg_regulator_k"),
        ]

        return [enabled, k]

    # ------------------------------------------------------------------
    # Effective values (UI + XYZ override)
    # ------------------------------------------------------------------

    def _effective_enabled(self, p, args) -> bool:
        enabled = bool(args[0]) if len(args) >= 1 else False
        xyz = getattr(p, "_cfg_regulator_xyz", {})
        if "enabled" in xyz:
            enabled = (xyz["enabled"] == "True")
        return enabled

    def _effective_k(self, p, args) -> float:
        k = float(args[1]) if len(args) >= 2 else 1.0
        xyz = getattr(p, "_cfg_regulator_xyz", {})
        if "k" in xyz:
            try:
                k = float(xyz["k"])
            except (TypeError, ValueError):
                pass
        return k

    # ------------------------------------------------------------------
    # Metadata write + early publish of the enable flag
    # ------------------------------------------------------------------

    def process(self, p, *args):
        # process() runs once before the batch loop and before the
        # process_before_every_sampling phase, so publishing here lets the
        # sentinel Script decide whether to register its hook this pass.
        enabled = self._effective_enabled(p, args)
        k = self._effective_k(p, args)
        set_runtime(enabled, k)
        if enabled:
            p.extra_generation_params["cfg_regulator"] = "enabled"
            p.extra_generation_params["cfg_regulator_k"] = round(k, 4)

    # ------------------------------------------------------------------
    # Sampling hook (correct timing for forge_objects.unet)
    # ------------------------------------------------------------------

    def process_before_every_sampling(self, p, *args, **kwargs):
        enabled = self._effective_enabled(p, args)
        k = self._effective_k(p, args)
        # Refresh in case a second pass (hires.fix) has different UI plumbing.
        set_runtime(enabled, k)
        if not enabled:
            return
        if not _has_forge_backend(p):
            _warn_no_forge("process_before_every_sampling")
            return
        unet = p.sd_model.forge_objects.unet.clone()
        apply_regulator(unet, k)
        p.sd_model.forge_objects.unet = unet
        logger.debug("[CFG Regulator] regulator applied (k=%.3f)", k)


# ---------------------------------------------------------------------------
# XYZ Grid support (sweep Enabled / k)
# ---------------------------------------------------------------------------

def _set_xyz_value(p, x: Any, xs: Any, *, field: str) -> None:
    if not hasattr(p, "_cfg_regulator_xyz"):
        p._cfg_regulator_xyz = {}
    p._cfg_regulator_xyz[field] = x


def _register_xyz_axes() -> None:
    xyz_grid = None
    for script in scripts.scripts_data:
        if script.script_class.__module__ == "xyz_grid.py":
            xyz_grid = script.module
            break

    if xyz_grid is None:
        return

    new_axes = [
        xyz_grid.AxisOption(
            "(CFG Regulator) Enabled",
            str,
            partial(_set_xyz_value, field="enabled"),
            choices=lambda: ["True", "False"],
        ),
        xyz_grid.AxisOption(
            "(CFG Regulator) k",
            float,
            partial(_set_xyz_value, field="k"),
        ),
    ]

    if not any(x.label.startswith("(CFG Regulator)") for x in xyz_grid.axis_options):
        xyz_grid.axis_options.extend(new_axes)


def _on_before_ui() -> None:
    try:
        _register_xyz_axes()
    except Exception:
        print(
            f"[sd-webui-CFGRegulator] XYZ Grid registration failed:\n{traceback.format_exc()}",
            file=sys.stderr,
        )


script_callbacks.on_before_ui(_on_before_ui)
