"""
core.py - CFG Regulator (guidance-stack limiter)
=================================================
Location: extensions/sd-webui-CFGRegulator/sd_webui_cfg_regulator/core.py

Purpose
-------
When several CFG-axis guidance extensions are stacked (for example TCFG,
SkimmedCFG, DifferenceCFG, CFGZeroStar, FreSca, MaHiRo), their corrections
accumulate and can overshoot, degrading the image (over-saturation, blown
structure). This extension does NOT try to find an "optimal" setting. It works
like an audio limiter: it measures how much correction the whole stack added on
top of the plain CFG output and hard-clamps that correction to a fixed multiple
(k) of the base CFG guidance magnitude.

    base   = plain CFG output      = uncond + s * (cond - uncond)
    G      = base guidance vector  = base - uncond = s * (cond - uncond)
    final  = output after the whole extension stack
    delta  = final - base          = total correction the stack added

    Rule (per sample, one meter for the whole image):
        if ||delta|| > k * ||G||:
            final = base + delta * (k * ||G|| / ||delta||)

    k = 1.0 means the stack may add a correction as large as the base CFG push
    itself, i.e. up to roughly twice the base guidance. Smaller k clamps
    harder; larger k is more permissive. k = 0.0 forces plain CFG (all stack
    correction removed), which is a useful A/B endpoint.

Two-hook design (two separate Script classes)
---------------------------------------------
A "sentinel" records the pristine base BEFORE any stack hook runs; a
"regulator" clamps the accumulated correction AFTER every stack hook has run.
They are two Script classes with different sorting_priority because, on
reForge, hook order follows the Script sorting order:

    Sentinel  sorting_priority 12.5  (before TCFG 13.0)
    Regulator sorting_priority 16.0  (after  MaHiRo 15.5)

Backend-adaptive hooking (same pattern as the rest of the SETI suite):
    * reForge / Forge Classic : sentinel  = Pre-CFG  (conds_out is pristine)
                                regulator = Post-CFG (final denoised)
    * Forge Neo               : sentinel  = Post-CFG (raw predictions; inserted
                                            first by priority)
                                regulator = Post-CFG (inserted last)

Registration order (v1.1)
-------------------------
Earlier releases assumed that on reForge the Script sorting_priority also
orders the hooks, and therefore appended the regulator plainly:

    "appended; Script order already places it after MaHiRo (15.5)"

That assumption is false. In reForge (A1111 1.10 RC base) sorting_priority
only orders the UI accordions; process_before_every_sampling callbacks run in
script LOAD order, i.e. the alphabetical order of the extension directories.
"sd-webui-CFGRegulator" sorts before "sd-webui-FreSca" and "sd-webui-MaHiRo",
so the limiter was in fact registered - and therefore ran - BEFORE most of the
stack it is supposed to measure. It clamped a correction that had not been
applied yet.

v1.1 inserts by priority on BOTH backends, so the regulator lands last
regardless of load order.

The two hooks have different ordering requirements and are handled differently:

  * regulator (post-CFG, priority 16.5) participates in the suite's priority
    ordering via _priority_insert_post_cfg. 16.5 is above CFGNorm's 16.0 so
    the limiter measures the fully finished output, including CFGNorm's
    normalization. (Earlier releases used 16.0, colliding with CFGNorm.)

  * sentinel (pre-CFG on reForge) must be FIRST, unconditionally - not merely
    ordered relative to tagged siblings. Applying the priority-insert helper
    here would be actively harmful: that helper leaves untagged third-party
    hooks where they are and inserts only ahead of the first TAGGED hook with
    a greater priority, so while TCFG / SkimmedCFG / DifferenceCFG carry no
    priority attribute the sentinel would be appended at the END and would
    record an already-modified conds_out. It is therefore inserted at index 0.
    This is safe for anything else in the list because the sentinel is a
    passive observer: it returns conds_out untouched and only records state.

Scope
-----
The regulator only sees corrections that land in the post-CFG denoised the
plain-CFG combine produces. That covers the additive post-CFG chain
(TCFG -> ... -> MaHiRo / FreSca). NAG (attention layer) and Differential
Diffusion (denoise mask) act outside this path and are NOT regulated.

Shared state
------------
Sentinel and regulator are separate Script classes, so they cannot share a
closure. They communicate through a module-level dict. WebUI runs one sampling
job at a time, so a module global is safe here: the sentinel overwrites it every
step and the regulator reads it in the same step. This intentionally does NOT
use model_options, because on reForge the sentinel is a Pre-CFG hook whose args
dict is not guaranteed to carry "model_options", and the sentinel/regulator pair
is a single system rather than two independent extensions.
"""

import logging
import os
import sys

import torch

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# SETI-suite debug helper (duplicated per extension; variable name is the
# suite-wide convention, implementation stands alone)
# ---------------------------------------------------------------------------

def _read_debug_level() -> int:
    """Parse SD_WEBUI_SETI_DEBUG once at import. Any unparsable value -> 0.

    0 -> off, 1 -> registration-time diagnostics, 2 -> reserved for per-step.
    """
    raw = os.environ.get("SD_WEBUI_SETI_DEBUG", "")
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


_DEBUG_LEVEL = _read_debug_level()


def _debug_log(msg: str) -> None:
    """Emit on both channels (reForge shows module-level logger output, Forge
    Neo suppresses it and only shows the stderr print). Callers gate on
    _DEBUG_LEVEL so the disabled path costs nothing."""
    logger.warning(msg)
    print(msg, file=sys.stderr)


MARKER = "sd_webui_cfg_regulator_v1"

_MARK_ATTR = "_sd_webui_cfg_regulator_marker"
_ROLE_ATTR = "_sd_webui_cfg_regulator_role"
_PRIO_ATTR = "_sd_webui_priority"

_SENTINEL_PRIORITY = 12.5

# Mirrors CFGRegulatorScript.sorting_priority in the script layer; kept in sync
# manually. 16.5 (was 16.0) puts the limiter strictly after CFGNorm (16.0), so
# the correction it measures includes every other post-CFG hook of the suite.
_REGULATOR_PRIORITY = 16.5

# Below this base-guidance norm there is effectively no CFG push to scale
# against, so clamping is skipped to avoid removing the stack's whole effect.
# Plain decimal notation on purpose (0.0000001 == one ten-millionth).
_GNORM_FLOOR = 0.0000001

# Per-step shared channel. The sentinel hook writes base / gnorm here and the
# regulator hook reads them within the same sampling step. "enabled" and "k" are
# published from the Script layer (see set_runtime) before sampling starts.
_STATE = {
    "enabled": False,
    "k": 1.0,
    "base": None,
    "gnorm": None,
}


# ---------------------------------------------------------------------------
# Backend detection (duplicated; identical logic to the rest of the suite)
# ---------------------------------------------------------------------------

_BACKEND_IS_NEO = None  # cached


def _is_forge_neo_backend() -> bool:
    """Return True on Forge Neo, False on reForge / Forge Classic.

    Forge Neo ships backend.sampling.sampling_function with
    sampling_function_inner and calc_cond_uncond_batch; reForge / Classic use
    ldm_patched.modules.samplers instead. On Forge Neo the pre-CFG hook fires
    before model evaluation, so predictions are only available post-CFG.
    """
    global _BACKEND_IS_NEO
    if _BACKEND_IS_NEO is not None:
        return _BACKEND_IS_NEO

    is_neo = False
    try:
        from backend.sampling import sampling_function as _sf
        is_neo = (
            hasattr(_sf, "sampling_function_inner")
            and hasattr(_sf, "calc_cond_uncond_batch")
        )
    except Exception:
        is_neo = False

    _BACKEND_IS_NEO = is_neo
    logger.debug(
        "[CFGRegulator] backend detected: %s",
        "Forge Neo" if is_neo else "reForge / Forge Classic",
    )
    return is_neo


# ---------------------------------------------------------------------------
# Priority-ordered insertion for the post-CFG list (duplicated helper; used on
# every backend since v1.1, not just Forge Neo)
# ---------------------------------------------------------------------------

def _priority_insert_post_cfg(unet, fn) -> None:
    """Insert fn into unet.model_options["sampler_post_cfg_function"] keeping
    SETI-suite hooks (those carrying _sd_webui_priority) in ascending priority
    order. Third-party hooks without that attribute are left where they are;
    only fn's position relative to tracked hooks is decided.
    """
    key = "sampler_post_cfg_function"
    existing = unet.model_options.get(key, [])
    priority = getattr(fn, _PRIO_ATTR)

    insert_at = len(existing)
    for i, other in enumerate(existing):
        other_priority = getattr(other, _PRIO_ATTR, None)
        if other_priority is not None and other_priority > priority:
            insert_at = i
            break

    unet.model_options[key] = existing[:insert_at] + [fn] + existing[insert_at:]


def _insert_pre_cfg_first(unet, fn) -> None:
    """Insert fn at index 0 of unet.model_options["sampler_pre_cfg_function"].

    Deliberately NOT the priority-ordered helper. The sentinel's requirement is
    absolute rather than relative: it must observe a pristine conds_out, so it
    has to precede every other pre-CFG hook, including third-party hooks and
    suite hooks that do not (yet) carry a priority attribute. The priority
    helper would append it behind those, defeating the whole mechanism.

    Front insertion is harmless to the displaced hooks because the sentinel
    returns conds_out unmodified; it only records state.

    A new list is built rather than mutating in place, matching the semantics
    of ldm_patched's set_model_sampler_pre_cfg_function.
    """
    key = "sampler_pre_cfg_function"
    existing = unet.model_options.get(key, [])
    unet.model_options[key] = [fn] + existing


# ---------------------------------------------------------------------------
# Norm helper
# ---------------------------------------------------------------------------

def _l2_per_sample(x):
    """L2 norm reduced over all non-batch dims, keepdim so it broadcasts back.

    Rank-agnostic: works for 4-D SDXL latents (B, C, H, W) and 5-D Anima /
    NextDiT latents (B, C, T, H, W). Each sample in the batch gets its own
    scalar meter, so one image never clamps another.
    """
    dims = tuple(range(1, x.ndim))
    return torch.linalg.vector_norm(x, dim=dims, keepdim=True)


# ---------------------------------------------------------------------------
# Sentinel hook factories (record the pristine base for this step)
# ---------------------------------------------------------------------------

def _make_sentinel_pre_fn():
    """reForge / Forge Classic - PRE-CFG.

    conds_out is pristine here because the sentinel Script (priority 12.5)
    registered its pre-CFG hook before every other SETI guidance Script. The
    hook only records state; it returns conds_out untouched.
    """
    @torch.no_grad()
    def _fn(args):
        conds_out = args["conds_out"]
        if not _STATE["enabled"]:
            return conds_out
        cond = conds_out[0]
        uncond = conds_out[1]
        if uncond is None or not torch.any(uncond):
            _STATE["base"] = None
            _STATE["gnorm"] = None
            return conds_out
        s = args["cond_scale"]
        base = uncond + s * (cond - uncond)          # plain CFG output
        _STATE["base"] = base
        _STATE["gnorm"] = _l2_per_sample(base - uncond)  # || s * (cond - uncond) ||
        return conds_out

    _set_marks(_fn, "sentinel", _SENTINEL_PRIORITY)
    return _fn


def _make_sentinel_post_fn():
    """Forge Neo - POST-CFG.

    On Forge Neo cond/uncond predictions are raw (fresh per hook), so the
    pristine base is reconstructed from them regardless of this hook's position.
    Priority 12.5 still keeps it ahead of the regulator. Returns denoised
    untouched so any earlier hook's output is preserved.
    """
    @torch.no_grad()
    def _fn(args):
        denoised = args["denoised"]
        if not _STATE["enabled"]:
            return denoised
        cond = args.get("cond_denoised")
        uncond = args.get("uncond_denoised")
        if cond is None or uncond is None or not torch.any(uncond):
            _STATE["base"] = None
            _STATE["gnorm"] = None
            return denoised
        s = args["cond_scale"]
        base = uncond + s * (cond - uncond)
        _STATE["base"] = base
        _STATE["gnorm"] = _l2_per_sample(base - uncond)
        return denoised

    _set_marks(_fn, "sentinel", _SENTINEL_PRIORITY)
    return _fn


# ---------------------------------------------------------------------------
# Regulator hook factory (POST-CFG on both backends)
# ---------------------------------------------------------------------------

def _make_regulator_fn(k: float):
    """Clamp the stack's accumulated correction to k * base-guidance norm.

    Reads the pristine base recorded by the sentinel for this step. If the
    sentinel did not record one (uncond off, or state cleared), or shapes do
    not match, the output is passed through unchanged.
    """
    @torch.no_grad()
    def _fn(args):
        final = args["denoised"]
        if not _STATE["enabled"]:
            return final
        base = _STATE["base"]
        gnorm = _STATE["gnorm"]
        if base is None or gnorm is None:
            return final
        if base.shape != final.shape:
            # Shape changed between the two hooks (batch / regional change);
            # skip rather than risk a bad broadcast.
            return final

        delta = final - base
        dnorm = _l2_per_sample(delta)
        ceiling = k * gnorm

        # Per-sample factor: shrink only the samples that exceed the ceiling.
        # Guard a near-zero base guidance (nothing to scale against) and any
        # division by zero. torch.where evaluates both branches, so the divisor
        # is floored even where the "keep" branch is selected.
        over = (dnorm > ceiling) & (gnorm > _GNORM_FLOOR) & (dnorm > 0)
        factor = torch.where(
            over,
            ceiling / dnorm.clamp_min(_GNORM_FLOOR),
            torch.ones_like(dnorm),
        )
        return base + delta * factor

    _set_marks(_fn, "regulator", _REGULATOR_PRIORITY)
    return _fn


# ---------------------------------------------------------------------------
# Marker helpers
# ---------------------------------------------------------------------------

def _set_marks(fn, role: str, priority: float) -> None:
    setattr(fn, _MARK_ATTR, MARKER)
    setattr(fn, _ROLE_ATTR, role)
    setattr(fn, _PRIO_ATTR, priority)


def _is_role(fn, role: str) -> bool:
    return (
        getattr(fn, _MARK_ATTR, None) == MARKER
        and getattr(fn, _ROLE_ATTR, None) == role
    )


def _remove_role(unet, role: str) -> None:
    """Remove only this extension's hooks of the given role, from both the pre-
    and post-CFG lists, leaving every other hook untouched."""
    for key in ("sampler_pre_cfg_function", "sampler_post_cfg_function"):
        existing = unet.model_options.get(key)
        if isinstance(existing, list):
            unet.model_options[key] = [fn for fn in existing if not _is_role(fn, role)]


# ---------------------------------------------------------------------------
# Runtime publish (called from the Script layer before sampling)
# ---------------------------------------------------------------------------

def set_runtime(enabled: bool, k: float) -> None:
    """Publish the current enable flag and k so the hooks (which fire during
    sampling) see them. Clears any stale base when disabled."""
    _STATE["enabled"] = bool(enabled)
    _STATE["k"] = float(k)
    if not enabled:
        _STATE["base"] = None
        _STATE["gnorm"] = None


def is_enabled() -> bool:
    return bool(_STATE["enabled"])


# ---------------------------------------------------------------------------
# Public API - sentinel
# ---------------------------------------------------------------------------

def remove_sentinel_patches(unet) -> None:
    _remove_role(unet, "sentinel")


def apply_sentinel(unet):
    """Register the sentinel on the correct hook for the backend.

      * Forge Neo               -> Post-CFG, priority-ordered to run first.
      * reForge / Forge Classic -> Pre-CFG (pristine conds_out).
    """
    remove_sentinel_patches(unet)
    if _is_forge_neo_backend():
        _priority_insert_post_cfg(unet, _make_sentinel_post_fn())
        where = "Forge Neo post-CFG (priority-inserted)"
    else:
        # v1.1: front insertion instead of a plain append. See the module
        # docstring - the sentinel must precede every other pre-CFG hook.
        _insert_pre_cfg_first(unet, _make_sentinel_pre_fn())
        where = "reForge pre-CFG (inserted first)"
    logger.debug("[CFGRegulator] sentinel registered (%s)", where)
    if _DEBUG_LEVEL >= 1:
        _debug_log(
            f"[SETI-DEBUG][CFGRegulator] sentinel registered: "
            f"priority={_SENTINEL_PRIORITY} via {where}"
        )
    return unet


# ---------------------------------------------------------------------------
# Public API - regulator
# ---------------------------------------------------------------------------

def remove_regulator_patches(unet) -> None:
    _remove_role(unet, "regulator")


def apply_regulator(unet, k: float):
    """Register the regulator as a Post-CFG hook on either backend.

    Priority-inserted on BOTH backends since v1.1, so priority 16.5 puts it
    last in the chain regardless of extension load order. The previous reForge
    branch appended plainly on the assumption that Script sorting_priority
    ordered the hooks; it does not, and the limiter ran ahead of most of the
    stack it measures.
    """
    remove_regulator_patches(unet)
    fn = _make_regulator_fn(float(k))
    _priority_insert_post_cfg(unet, fn)
    logger.debug("[CFGRegulator] regulator registered (post-CFG, priority %s)",
                 _REGULATOR_PRIORITY)
    if _DEBUG_LEVEL >= 1:
        _debug_log(
            f"[SETI-DEBUG][CFGRegulator] regulator registered: "
            f"priority={_REGULATOR_PRIORITY} k={float(k)}; the sampling-time "
            f"chain dump emitted by sd-webui-FreSca is the authoritative "
            f"call order"
        )
    return unet
