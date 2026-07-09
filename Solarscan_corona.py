# MLAStro SHG Corona Burst Scanner — v2-corona
# Interleaved unsaturated / saturated scanning for coronal / prominence work.
#
# What this is: a corona-imaging variant of the Fast Burst Scanner. Corona and
# off-limb prominence detail is orders of magnitude fainter than the disk, so
# it wants a long exposure that deliberately SATURATES (clips) the disk. But a
# clipped disk carries no usable photometry, so every so often we also take one
# properly-exposed UNSATURATED scan as a disk reference. The two go to
# different SharpCap target names so they land in separate folders.
#
# Cadence (all configurable):
#     [ 1 unsaturated ] [ SATURATED_PER_LOOP saturated ]  ×  NUM_LOOPS
#   e.g. 1 unsat, 10 sat, 1 unsat, 10 sat, ...
#
# Two things differ from the plain fast-paced script, both forced by the long
# saturated exposure (see the inline notes where they happen):
#   1. Alignment (limb-find + Dec-centre + auto-expose) always runs at the
#      UNSATURATED exposure. A saturated frame clips to a near-uniform white,
#      which collapses the stddev signal the limb finder relies on — it would
#      never see the edge. We switch to the long exposure only for the capture
#      slew itself, then revert.
#   2. Scan speed is recomputed from the LIVE frame rate for every scan, and
#      the dark-sky lead-in is scaled by that scan speed. A long exposure drops
#      fps hugely; the original fixed-rate / fixed-time lead-in only lands right
#      when scan_speed ≈ LIMB_SEARCH_SPEED*SIDEREAL (true at high fps, wrong at
#      low fps), so at long exposures it would stop the scan short of the disk.
#
# ── Inherited architecture (unchanged from the v2 fast-paced scanner) ─────────
#   - Limb signal is stddev (Item2), not mean brightness.
#   - All brightness/edge measurement happens inside a FrameCaptured handler on
#     the live stream; the mount never stops to measure.
#   - Dec centering compares mean of left vs right half via Frame.CutROI.
#   - Auto-exposure targets a histogram percentile at a fraction of full scale.
#   - Ctrl+C aborts: stops mount, detaches handlers, returns cleanly.
#
# Acknowledgements:
#   The event-driven measurement architecture — staying in MONO16, attaching a
#   FrameCaptured handler to the live stream, and using Frame.GetStats().Item2
#   (stddev) plus Frame.CutROI(Rectangle(...)) to measure the disk with no
#   temp-file round-trip — is directly inspired by Patrick Hsieh's
#   (FlankerOneTwo) SHGScan project: https://github.com/FlankerOneTwo/SHGScan
#   Thanks also to Fabio Silvi for the SideOfPier-aware Dec centering.

import time
import clr
# SharpCap runs IronPython, which can import .NET types via `clr`. We need
# System.Drawing.Rectangle because that's the type SharpCap's Frame.CutROI
# expects when picking a sub-region of a frame.
clr.AddReference("System.Drawing")
from System.Drawing import Rectangle

# ══════════════════════════════════════════════════════════════════════════════
# PARAMETERS
# ══════════════════════════════════════════════════════════════════════════════

# ── Hardware ──────────────────────────────────────────────────────────────────
# Together these define the image scale: arcsec/pixel = 206265 * (PIXEL_SIZE/1000) / FOCAL_LENGTH.
# SOLAR_DIAMETER varies through the year by ~3% — 1920" is a safe annual mean.
# SIDEREAL is the ASCOM unit conversion: a "1.0x" mount slew = 15.04"/s of axis motion.
FOCAL_LENGTH       = 663     # mm
PIXEL_SIZE         = 2       # um (G3M678M)
SIDEREAL           = 15.04   # arcsec/s per sidereal multiplier unit
SOLAR_DIAMETER     = 1920.0  # arcsec

# ── Corona cadence ────────────────────────────────────────────────────────────
# One loop = 1 unsaturated scan followed by SATURATED_PER_LOOP saturated scans.
# The whole loop repeats NUM_LOOPS times.
NUM_LOOPS          = 3       # total loops (each: 1 unsat + N sat)
SATURATED_PER_LOOP = 10      # saturated scans between each unsaturated one

# ── Target names (→ separate SharpCap capture sub-folders) ────────────────────
# SharpCap.TargetName drives the per-object sub-folder under the configured
# capture folder, so distinct names keep the two data sets apart on disk.
TARGET_UNSATURATED = "corona_unsat"
TARGET_SATURATED   = "corona_sat"

# ── Exposure ──────────────────────────────────────────────────────────────────
# Unsaturated scans auto-expose the disk (ENABLE_AUTO_EXP). Saturated scans use
# a fixed long exposure that clips the disk to reveal faint off-limb structure.
# Exposure control .Value is in milliseconds for most ZWO/QHY/Touptek drivers.
SATURATED_EXPOSURE_MS = 5.0   # fixed long exposure for saturated scans
UNSAT_EXPOSURE_SEED_MS = 0.5   # AE seed / fallback when AE is disabled
# After changing exposure, wait this many frame-times (min EXP_SETTLE_MIN s) so
# the live stream and CurrentFrameRate reflect the new value before we meter/scan.
EXP_SETTLE_FRAMES  = 3
EXP_SETTLE_MIN     = 0.5

# ── Scanning ──────────────────────────────────────────────────────────────────
# RETURN_MULTIPLIER and LIMB_SEARCH_SPEED are sidereal multipliers — the value
# passed to mount.MoveAxis(). 32x sidereal ≈ 481"/s.
ENABLE_CAPTURE     = True
ENABLE_AUTO_EXP    = True
PADDED_DURATION    = 3       # seconds of sky captured before/after the disk
RETURN_MULTIPLIER  = 32.0    # fast slew rate (no capture)

# ── Limb detection (stddev-based) ─────────────────────────────────────────────
LIMB_SEARCH_SPEED  = 4.0     # forward search multiplier
LIMB_SAMPLE_INTERVAL = 0.05  # how often to poll the watcher (s)
LIMB_MAX_SEARCH    = 120     # seconds before giving up
# Absolute stddev floor that counts as "on disk". At MONO16, sensor dark
# noise stddev is ~20-100, on-disk stddev is typically 10000+.
LIMB_STDDEV_MIN    = 500
# Stddev above this = clearly on disk (used to decide whether to back off first).
ON_DISK_STDDEV     = 2000
# Dynamic threshold multiplier over observed dark baseline.
LIMB_DARK_MULT     = 5.0

# ── Dec centering (geometric: disk-edge midpoint on the width/Dec axis) ───────
# center_dec finds the two limb crossings along the slit (a brightness profile
# across the frame width) and drives their MIDPOINT to frame centre. Geometric,
# so a left/right brightness gradient (vignetting, continuum tilt) can't bias it
# the way mean-balancing did — that locked onto the brightness centroid and left
# the disk a fixed amount to one side every time.
DEC_CENTER_TOLERANCE = 0.01  # |mid - centre| as a fraction of half-width => OK
DEC_MAX_CORRECTIONS = 6
DEC_NUDGE_SPEED    = 3.0      # sidereal multiplier for Dec nudges
DEC_SETTLE_TIME    = 0.3      # settle after a nudge before re-measuring
DEC_PROFILE_STRIPS = 64       # vertical strips used to build the width profile
DEC_EDGE_FRACTION  = 0.5      # half-max threshold that marks a disk edge
DEC_MIN_CONTRAST   = 0.15     # (max-min)/max below this => no usable edges
DEC_DIRECTION_SIGN = 1        # flip to -1 if centering drives the wrong way
# Re-centre Dec at disk centre on the return pass of saturated scans. The return
# slew already crosses disk centre, so this is nearly free. 1 = every saturated
# scan, 2 = every other, 0 = disable (only the per-loop unsaturated pass centres).
DEC_RECENTER_EVERY_SAT = 1

# ── Auto-exposure (histogram percentile) ──────────────────────────────────────
# Drive the specified percentile of the histogram to a target fraction of full
# scale. Prevents continuum-peak clipping that a mean-based target can't see.
# 0.995 = look at the 99.5th percentile (ignores a few hot pixels).
# 0.88  = aim for that percentile at 88% of full scale (leaves headroom).
EXP_PERCENTILE     = 0.995
EXP_TARGET_LEVEL   = 0.88
EXP_TOLERANCE      = 0.04
EXP_MAX_ATTEMPTS   = 6

# ══════════════════════════════════════════════════════════════════════════════

# 206265 = arcseconds per radian. Multiplied by (pixel size / focal length) in
# matching length units, this gives the angular size each pixel subtends.
PIXEL_SCALE = 206265 * (PIXEL_SIZE / 1000.0) / FOCAL_LENGTH

# Time to slew half a solar diameter at the fast return rate. Used both to walk
# from limb to disk centre during alignment and to stop at disk centre on the
# saturated return pass for a re-centre.
HALF_DISK_RETURN_T = (SOLAR_DIAMETER / 2.0) / (RETURN_MULTIPLIER * SIDEREAL)

# `SharpCap` is a host-injected global available inside the SharpCap scripting
# console. Both will be None if the user has not connected a mount/camera; the
# script does not guard against that — fail loudly is better than silently.
mount = SharpCap.Mounts.SelectedMount
cam   = SharpCap.SelectedCamera

# IronPython 2.7 has no `nonlocal`, so we use a one-element list as a mutable
# closure cell. Ctrl+C in the SharpCap console raises KeyboardInterrupt at
# the `try:` block far below; we set the flag there and check it in every
# wait loop so handlers and watchers can exit cleanly.
_abort = [False]

# Last converged unsaturated exposure (ms). Reused to (a) seed auto-exposure so
# it starts near the answer even right after a long saturated block, and (b)
# restore a limb-detectable exposure for alignment between saturated scans.
_unsat_exp = [UNSAT_EXPOSURE_SEED_MS]

def check_abort():
    if _abort[0]:
        raise KeyboardInterrupt()

def ra_diff_arcsec(ra1, ra2):
    """Signed RA difference in arcsec, handling the 0/24h wrap-around.

    `mount.RA` returns hours in [0, 24). A naive subtraction of 23.9h - 0.1h
    would give 23.8h (~360°), but the actual angular difference is 0.2h.
    Anything beyond ±12h crosses the wrap, so add/subtract 24 to bring it
    back into the short-arc range. 1 hour of RA = 15° = 54000".
    """
    diff = ra1 - ra2
    if diff > 12:
        diff -= 24
    elif diff < -12:
        diff += 24
    return diff * 15 * 3600

def full_scale():
    """Detect bit depth from current color space. MONO16 => 65535, MONO8 => 255."""
    try:
        cs = str(cam.Controls.ColourSpace.Value).upper()
        if "16" in cs:
            return 65535.0
        if "8" in cs:
            return 255.0
    except:
        pass
    return 65535.0

def set_exposure_ms(ms):
    """Set the camera exposure (ms) and wait for the live stream to settle to it.

    Long saturated exposures drop the frame rate sharply; we wait a few
    frame-times so CurrentFrameRate and the preview reflect the new exposure
    before we either meter fps or start a capture."""
    exp_ctrl = cam.Controls.FindByName("Exposure")
    exp_ctrl.Value = ms
    settle = max(EXP_SETTLE_FRAMES * ms / 1000.0, EXP_SETTLE_MIN)
    time.sleep(settle)

def compute_scan_params():
    """Read the live fps and derive the 1:1 scan speed and full scan duration.

    For a 1:1 reconstruction X:Y ratio the slit must traverse exactly one
    pixel-width of sky per captured frame:
        scan_speed (arcsec/s) = PIXEL_SCALE (arcsec/px) × fps (frames/s)
    Recomputing per scan couples the slew to whatever fps the CURRENT exposure
    yields, so both the short unsaturated and long saturated scans stay 1:1."""
    fps = cam.CurrentFrameRate
    if fps <= 0:
        fps = 1.0
    scan_multiplier = PIXEL_SCALE * fps / SIDEREAL
    scan_speed      = scan_multiplier * SIDEREAL
    crossing_time   = SOLAR_DIAMETER / scan_speed
    # scan_duration includes PADDED_DURATION seconds of dark-sky padding on each
    # side of the disk, captured at the same scan_speed.
    scan_duration   = PADDED_DURATION * 2 + crossing_time
    return fps, scan_multiplier, scan_speed, scan_duration

# ── FrameCaptured watcher: latches stats from the live stream ─────────────────
# The FrameCaptured + Frame.GetStats() pattern used here is borrowed from
# Patrick Hsieh's SHGScan (https://github.com/FlankerOneTwo/SHGScan).
#
# SharpCap fires the camera's FrameCaptured event for every frame in the live
# preview. We attach a handler, let it run continuously, and latch only the
# most recent (mean, stddev) pair so the rest of the script can read "current
# brightness" at any moment without ever stopping the stream. This is the key
# trick that makes the event-driven architecture work.
class FrameWatcher:
    """Attaches a FrameCaptured handler and latches the most recent (mean, stddev)."""
    def __init__(self, camera):
        self.camera = camera
        self.latest = None
        # Guards against a frame arriving after stop() has begun unhooking.
        self._active = False

    def start(self):
        # `+=` on a .NET event subscribes the handler. SharpCap will then call
        # _on_frame on its capture thread for every frame until we unsubscribe.
        self.camera.FrameCaptured += self._on_frame
        self._active = True

    def stop(self):
        if self._active:
            try:
                self.camera.FrameCaptured -= self._on_frame
            except:
                # Some SharpCap builds throw if the handler was already detached
                # or the camera was disconnected — non-fatal, swallow it.
                pass
            self._active = False

    def _on_frame(self, sender, args):
        if not self._active:
            return
        try:
            # Frame.GetStats() returns a .NET Tuple<float, float>:
            #   Item1 = mean pixel value, Item2 = standard deviation.
            # IronPython exposes these as attributes (not [0] / [1] indices).
            s = args.Frame.GetStats()
            self.latest = (s.Item1, s.Item2)
        except:
            # Don't take down the live stream if a single frame's stats fail.
            pass

    def wait_first(self, timeout=3.0):
        """Block until the first frame has populated `latest`, or time out."""
        t0 = time.time()
        while self.latest is None:
            if time.time() - t0 > timeout:
                return False
            check_abort()
            time.sleep(0.05)
        return True

def _release_frame(fr):
    """Drop a CutROI sub-frame's buffer lease. SharpCap hands CutROI results an
    unpooled, locked buffer; if it's garbage-collected while still locked,
    SharpCap throws 'Disposing of locked buffer'. Release() (or Dispose() on
    builds that lack it) returns the lease immediately. Never raise."""
    try:
        fr.Release()
    except:
        try:
            fr.Dispose()
        except:
            pass

# ── One-shot frame grab: brightness profile across the width via CutROI ───────
# The Frame.CutROI(Rectangle(...)) approach for measuring sub-regions of a live
# frame (instead of writing it to disk and reading it back) is borrowed from
# Patrick Hsieh's SHGScan.
#
# We slice the frame into vertical strips across the WIDTH (the spatial / Dec
# axis) and take each strip's mean. A strip's mean = the brightness of that
# spatial position averaged over the spectral (height) axis, which washes out
# the Fraunhofer lines and leaves a clean disk-vs-sky step: high across the disk,
# low in the sky beyond each limb. center_dec uses that step to find the disk
# edges geometrically. Taken on a single fresh frame after the mount has settled.
def measure_disk_profile(timeout=3.0):
    """Capture one live frame, return (profile, width) where profile is a list of
    (centre_x, mean) per vertical strip across the frame width, or None."""
    # One-element list = mutable closure cell (IronPython 2.7 has no nonlocal).
    result = [None]

    def on_frame(sender, args):
        # Only act on the first frame after subscription; later ones are ignored.
        if result[0] is not None:
            return
        try:
            f = args.Frame
            # cam.ROI is the currently-set sensor ROI; the live frame has these
            # dimensions.
            roi = cam.ROI
            w = roi.Width
            h = roi.Height
            strips = max(8, min(DEC_PROFILE_STRIPS, w))
            sw = max(1, w // strips)
            profile = []
            x = 0
            while x < w:
                ww = min(sw, w - x)
                # Full-height strip => mean over the spectral axis at this x.
                # CutROI hands out an unpooled, locked buffer lease; it MUST be
                # released or SharpCap throws "Disposing of locked buffer" when it
                # later tries to recycle it (we make DEC_PROFILE_STRIPS of them per
                # measurement, on every saturated return). Release in finally so a
                # GetStats failure can't leak the lease either.
                strip = f.CutROI(Rectangle(x, 0, ww, h))
                try:
                    s = strip.GetStats()
                    profile.append((x + ww / 2.0, s.Item1))
                finally:
                    _release_frame(strip)
                x += ww
            result[0] = (profile, w)
        except Exception as e:
            # Smuggle the error back across the closure boundary as a tagged
            # tuple; the caller unpacks and prints it after detaching.
            result[0] = ("error", str(e))

    cam.FrameCaptured += on_frame
    try:
        t0 = time.time()
        while result[0] is None:
            if time.time() - t0 > timeout:
                return None
            check_abort()
            time.sleep(0.05)
    finally:
        # Always detach, even on timeout / abort, so we don't leak handlers.
        try:
            cam.FrameCaptured -= on_frame
        except:
            pass

    if isinstance(result[0], tuple) and result[0][0] == "error":
        print("  Profile error: {}".format(result[0][1]))
        return None
    return result[0]

def find_disk_edges(profile):
    """Locate the disk's left/right limb crossings in a width profile.

    Threshold at half-max between the profile's min (sky) and max (disk); the
    first and last strips above it are the edges. Returns
    (left_x, right_x, contrast, left_clipped, right_clipped) or None if the
    disk/sky contrast is too weak to trust (disk overfills, or we're off-disk).
    'clipped' means the disk runs past the frame on that side, so that edge is
    the frame border, not the true limb."""
    means = [m for (_, m) in profile]
    lo = min(means)
    hi = max(means)
    if hi <= 0:
        return None
    contrast = (hi - lo) / hi
    if contrast < DEC_MIN_CONTRAST:
        return None
    thr = lo + DEC_EDGE_FRACTION * (hi - lo)
    above = [i for i, m in enumerate(means) if m > thr]
    if not above:
        return None
    li = above[0]
    ri = above[-1]
    return (profile[li][0], profile[ri][0], contrast,
            li == 0, ri == len(means) - 1)

# ── Limb detection ────────────────────────────────────────────────────────────
# Using stddev (GetStats().Item2), not mean brightness, as the on-disk vs
# off-disk signal is an idea taken from Patrick Hsieh's SHGScan. The dynamic
# dark-baseline thresholding around it is local to this script.
#
# Why stddev and not mean: the SHG slit projects a spectrum onto the sensor.
# When the slit is on the solar disk that spectrum has dark Fraunhofer lines
# crossing it, so the per-frame stddev is enormous (typ. 10000+ at MONO16).
# Off-disk the frame is near-uniform sensor noise, so stddev is tiny (10s).
#
# IMPORTANT for corona: this only works at a NON-saturated exposure. A fully
# clipped (saturated) disk is uniformly white, which drops the stddev back down
# and hides the limb. That's why alignment always runs at the unsaturated
# exposure and the long exposure is applied only for the capture slew.
def find_solar_limb():
    # mount.MoveAxis(0, ...) is the RA axis; positive multiplier slews "east"
    # in the apparent-sky sense (sun appears to drift west across the slit
    # when the mount moves slower than sidereal in this direction).
    watcher = FrameWatcher(cam)
    watcher.start()
    try:
        if not watcher.wait_first():
            print("  No frames from camera")
            return False

        initial_stddev = watcher.latest[1]

        # If we started already on disk, find the leading limb by reversing
        # off the disk first, then resuming the forward search. This keeps the
        # rest of the routine simple — it only has to handle "we're in dark
        # sky and need to find the rising edge".
        if initial_stddev > ON_DISK_STDDEV:
            print("  On disk (stddev={:.0f}) - backing up...".format(initial_stddev), end="")
            mount.MoveAxis(0, -RETURN_MULTIPLIER)
            t0 = time.time()
            off_disk = False
            while (time.time() - t0) < LIMB_MAX_SEARCH:
                check_abort()
                if watcher.latest[1] < LIMB_STDDEV_MIN:
                    mount.Stop()
                    off_disk = True
                    print(" off after {:.1f}s".format(time.time() - t0))
                    time.sleep(0.3)  # let the mount settle before sampling dark
                    break
                time.sleep(LIMB_SAMPLE_INTERVAL)
            if not off_disk:
                mount.Stop()
                print(" FAILED")
                return False

        # Sample the actual dark-sky stddev and build a threshold relative to it,
        # rather than using a fixed absolute number. Hot pixels, gain settings,
        # and exposure time all change the noise floor; a relative threshold
        # adapts. We require all three: at least LIMB_DARK_MULT× the floor, at
        # least floor+300, and at least the absolute LIMB_STDDEV_MIN — whichever
        # is largest wins, so noisy darks don't trigger spurious "limb found".
        time.sleep(0.2)
        dark = watcher.latest[1]
        threshold = max(dark * LIMB_DARK_MULT, dark + 300.0, LIMB_STDDEV_MIN)

        # Slew forward at LIMB_SEARCH_SPEED (4× sidereal) and watch for the
        # stddev jump that marks the leading limb crossing into the slit.
        mount.MoveAxis(0, LIMB_SEARCH_SPEED)
        t0 = time.time()
        while (time.time() - t0) < LIMB_MAX_SEARCH:
            check_abort()
            s = watcher.latest[1]
            if s > threshold:
                mount.Stop()
                print("  Limb found stddev={:.0f} (dark={:.0f}, thr={:.0f}, {:.1f}s)".format(
                      s, dark, threshold, time.time() - t0))
                return True
            time.sleep(LIMB_SAMPLE_INTERVAL)

        mount.Stop()
        print("  Limb not found (dark={:.0f}, thr={:.0f})".format(dark, threshold))
        return False
    finally:
        watcher.stop()

# ── Dec centering ─────────────────────────────────────────────────────────────
def center_dec():
    """Centre the disk along the width (spatial / Dec) axis by its geometry.

    Find the two limb crossings in the width profile and drive their midpoint to
    frame centre. Because the offset is measured in pixels, PIXEL_SCALE converts
    it straight to arcsec and the Dec nudge time is computed exactly (near
    dead-beat) rather than guessed — so it typically settles in one step. Unlike
    mean-balancing, a brightness gradient can't bias where it lands.
    """
    half_disk_px = (SOLAR_DIAMETER / 2.0) / PIXEL_SCALE

    for iteration in range(1, DEC_MAX_CORRECTIONS + 1):
        check_abort()
        prof = measure_disk_profile()
        if prof is None:
            print("  Dec: frame read failed")
            return False
        profile, w = prof
        edges = find_disk_edges(profile)
        if edges is None:
            print("  Dec: no disk edges (low contrast / off-disk)")
            return False
        left_x, right_x, contrast, lclip, rclip = edges
        frame_center = w / 2.0

        if lclip and rclip:
            # Disk overfills the frame on both sides — no true limb visible to
            # anchor a midpoint. Bail rather than chase a bad centre.
            print("  Dec: disk fills frame (both limbs off-edge)")
            return False
        elif lclip:
            # Left limb off-frame => disk pushed left. Anchor off the visible
            # right limb, one disk-radius inward.
            mid = right_x - half_disk_px
        elif rclip:
            mid = left_x + half_disk_px
        else:
            mid = (left_x + right_x) / 2.0

        offset_px     = mid - frame_center           # + => disk centre right of frame centre
        offset_frac   = offset_px / (w / 2.0)
        offset_arcsec = offset_px * PIXEL_SCALE

        print("  Dec {}: L={:.0f} R={:.0f} mid={:.0f} ctr={:.0f} off={:+.0f}px ({:+.1f}\")".format(
              iteration, left_x, right_x, mid, frame_center, offset_px, offset_arcsec), end="")

        if abs(offset_frac) < DEC_CENTER_TOLERANCE:
            print("  OK")
            return True

        # Exact nudge: move |offset_arcsec| at DEC_NUDGE_SPEED×sidereal. Clamp
        # the low end so a small move still clears backlash, the high end so a
        # single misread can't trigger a long slew.
        nudge_time = abs(offset_arcsec) / (DEC_NUDGE_SPEED * SIDEREAL)
        nudge_time = max(0.05, min(nudge_time, 2.0))
        # DEC_DIRECTION_SIGN encodes which Dec sense moves the disk right in the
        # frame for this mount/optics; flip it if centering diverges.
        direction = DEC_DIRECTION_SIGN * (1 if offset_px > 0 else -1)

        # MoveAxis(1, ...) is the Dec axis (axis index 1); axis 0 is RA.
        mount.MoveAxis(1, direction * DEC_NUDGE_SPEED)
        time.sleep(nudge_time)
        mount.Stop()
        # Brief settle so the next profile reads a mechanically-still frame.
        time.sleep(DEC_SETTLE_TIME)
        print("  nudge {:.2f}s {}".format(nudge_time, "+" if direction > 0 else "-"))

    print("  Dec: max corrections")
    return False

# ── Histogram percentile measurement ──────────────────────────────────────────
def measure_percentile_pixel(pct, timeout=3.0):
    """Capture one frame, return pixel value at the given cumulative percentile.

    For pct=0.99, this returns the bin index N such that 99% of all pixels in
    the frame have a value <= N. We use this for auto-exposure: targeting the
    99.5th percentile is robust against a few hot pixels but still tracks the
    bright continuum peak of the spectrum, which is what we don't want to clip.
    """
    result = [None]

    def on_frame(sender, args):
        if result[0] is not None:
            return
        try:
            # CalculateHistogram() returns a Histogram object with a Values
            # property that is a list-of-channel-arrays. For mono cameras
            # there is one channel; Values[0] is its bin array. Each bin
            # holds the pixel count for that pixel value (0..255 for MONO8,
            # 0..65535 for MONO16).
            h = args.Frame.CalculateHistogram()
            bins = h.Values[0]
            nbins = len(bins)
            # Total pixel count = sum of all bins. Walk from bin 0 upward and
            # find the first bin where the running cumulative count crosses
            # `pct` of the total — that bin index is the percentile pixel value.
            total = 0
            for i in range(nbins):
                total += bins[i]
            if total <= 0:
                result[0] = 0
                return
            target_count = total * pct
            cum = 0
            for i in range(nbins):
                cum += bins[i]
                if cum >= target_count:
                    result[0] = i
                    return
            result[0] = nbins - 1
        except Exception as e:
            result[0] = ("error", str(e))

    cam.FrameCaptured += on_frame
    try:
        t0 = time.time()
        while result[0] is None:
            if time.time() - t0 > timeout:
                return None
            check_abort()
            time.sleep(0.05)
    finally:
        try:
            cam.FrameCaptured -= on_frame
        except:
            pass

    if isinstance(result[0], tuple) and result[0][0] == "error":
        print("  Histogram error: {}".format(result[0][1]))
        return None
    return result[0]

# ── Auto-exposure ─────────────────────────────────────────────────────────────
def auto_exposure():
    """Iteratively scale the exposure so the EXP_PERCENTILE pixel sits at
    EXP_TARGET_LEVEL of full scale.

    The signal we care about for SHG reconstruction is the continuum peak of
    the spectrum, which is well above the mean. A mean-based AE would happily
    drive that peak up into the clipping rail. Instead we look at the high
    percentile of the histogram and aim it at ~88% of full scale, leaving
    room above for atmospheric bumps without losing any line detail.
    """
    fs = full_scale()
    target_val = EXP_TARGET_LEVEL * fs  # absolute pixel value we're aiming for
    tol_val    = EXP_TOLERANCE * fs     # ± window that counts as "converged"

    # cam.Controls.FindByName returns the named control object; its .Value
    # property is read/write and is the exposure in milliseconds for most
    # ZWO/QHY/Touptek drivers under SharpCap.
    exp_ctrl = cam.Controls.FindByName("Exposure")
    entry_exp = exp_ctrl.Value  # remember starting value so we can revert on failure

    for attempt in range(EXP_MAX_ATTEMPTS):
        check_abort()
        p = measure_percentile_pixel(EXP_PERCENTILE)
        if p is None:
            print("  Auto-exp: measurement failed, reverting to {:.2f}ms".format(entry_exp))
            exp_ctrl.Value = entry_exp
            return False

        current_exp = exp_ctrl.Value
        print("  Exp {:.2f}ms  p{:.1f}={:.0f}/{:.0f} ({:.0%})".format(
              current_exp, EXP_PERCENTILE * 100, p, fs, p / fs), end="")

        if abs(p - target_val) < tol_val:
            print("  OK")
            return True

        if p > 0:
            # Linear approximation: brightness scales roughly with exposure,
            # so new_exp = current_exp × (target / measured). Clamp the
            # multiplier to [0.5, 2.0] so a single noisy/blocked frame can't
            # send the exposure to an extreme; we'll converge over a few
            # iterations instead.
            ratio = target_val / p
            ratio = max(0.5, min(2.0, ratio))
            new_exp = current_exp * ratio
            exp_ctrl.Value = new_exp
            # Wait long enough for the new exposure to take effect on at
            # least one frame before we measure again.
            time.sleep(0.3)
            print("  -> {:.2f}ms".format(new_exp))
        else:
            # Zero percentile = no signal at all, so the multiplier would
            # be infinite. Bail rather than ramp exposure into oblivion.
            print("  (no signal)")
            exp_ctrl.Value = entry_exp
            return False

    # Fell through without converging — don't leave a possibly-bad value.
    print("  Auto-exp: max attempts, reverting to {:.2f}ms".format(entry_exp))
    exp_ctrl.Value = entry_exp
    return False

# ── Alignment routines ────────────────────────────────────────────────────────
# do_full_alignment: re-find the limb, walk to disk centre, re-centre Dec, set
# the UNSATURATED exposure (auto or fixed), then walk back to the limb. Used at
# the start of every loop (the unsaturated scan). Returns the RA of the leading
# limb, or False on failure.
#
# do_quick_realign: just re-find the leading limb. Used for the saturated scans
# within a loop, where Dec/exposure are assumed not to have drifted enough to
# need re-tuning. Must be called at a non-saturated exposure (see find_solar_limb).
def do_full_alignment():
    print("\n  Full alignment...")
    # Set a known non-saturated exposure BEFORE the limb find and Dec centering.
    # Otherwise both run at whatever the camera was last left at — at session
    # start that's whatever the SharpCap UI had (possibly the saturated value),
    # i.e. exactly the clipped-disk case find_solar_limb / center_dec can't read.
    # _unsat_exp[0] is the AE seed on the first loop, the last converged
    # unsaturated value thereafter.
    set_exposure_ms(_unsat_exp[0])
    print("  (align @ {:.2f}ms)".format(cam.Controls.FindByName("Exposure").Value))
    if not find_solar_limb():
        return False
    limb_ra = mount.RA  # remembered so we can return here later

    # Time to walk half a solar diameter at RETURN_MULTIPLIER × sidereal.
    # This puts us roughly at the centre of the disk for Dec measurement.
    half_t = (SOLAR_DIAMETER / 2.0) / (RETURN_MULTIPLIER * SIDEREAL)
    mount.MoveAxis(0, RETURN_MULTIPLIER)
    time.sleep(half_t)
    mount.Stop()
    time.sleep(0.2)

    print("  Dec centering...")
    center_dec()

    # Let the mount fully damp before sampling brightness. The per-iteration
    # DEC_SETTLE_TIME inside center_dec is too short for the SAL-33 with a
    # 4" OTA — consecutive nudges accumulate mechanical oscillation.
    time.sleep(1.0)

    if ENABLE_AUTO_EXP:
        print("  Auto-exposure (unsaturated)...")
        # Seed AE from the last converged unsaturated exposure so it starts
        # near the answer even right after a long saturated block (from which
        # the clamped-ratio AE would otherwise take many iterations to descend).
        set_exposure_ms(_unsat_exp[0])
        if auto_exposure():
            _unsat_exp[0] = cam.Controls.FindByName("Exposure").Value
    else:
        # AE disabled: use the fixed unsaturated exposure directly.
        set_exposure_ms(_unsat_exp[0])

    # Walk back to the leading limb so the actual scan starts in the right place.
    mount.MoveAxis(0, -RETURN_MULTIPLIER)
    time.sleep(half_t)
    mount.Stop()
    time.sleep(0.2)

    return limb_ra

def do_quick_realign():
    # Realign at the unsaturated exposure — a saturated frame clips to a
    # near-uniform white the stddev limb finder can't read. Set it here so the
    # routine is self-contained and can never run the search at the wrong exposure.
    set_exposure_ms(_unsat_exp[0])
    print("  Quick realign @ {:.2f}ms...".format(cam.Controls.FindByName("Exposure").Value))
    if not find_solar_limb():
        return False
    return mount.RA

# ── One scan (capture) ────────────────────────────────────────────────────────
def run_scan(target_name, exposure_ms, limb_ra, label):
    """Set the capture exposure/target, position the dark-sky lead-in, then
    slew across the disk while capturing. Returns (displacement_arcsec,
    return_time_s). Assumes the mount is parked at the leading limb (limb_ra).

    The exposure is applied HERE, after alignment, so the disk can be saturated
    for the capture without blinding the limb finder that ran during alignment.
    """
    # Apply the capture exposure and let the frame rate settle to it, then meter
    # the live fps so the scan speed matches THIS exposure's frame rate (1:1).
    set_exposure_ms(exposure_ms)
    fps, scan_multiplier, scan_speed, scan_duration = compute_scan_params()

    # Dark-sky lead-in. We back up by exactly the leading padding distance
    # (PADDED_DURATION worth of travel at the scan speed) so that the scan,
    # run at scan_speed for scan_duration, ramps in on sky and still reaches
    # the trailing limb. Scaling the back-up TIME by scan_speed (rather than
    # sleeping a fixed PADDED_DURATION at a fixed rate, as the fast-paced script
    # does) is what keeps this correct at the low fps of a long saturated
    # exposure — otherwise the huge over-back-up would stop the scan short.
    lead_distance = PADDED_DURATION * scan_speed
    back_time = lead_distance / (LIMB_SEARCH_SPEED * SIDEREAL)
    mount.MoveAxis(0, -LIMB_SEARCH_SPEED)
    time.sleep(back_time)
    mount.Stop()
    time.sleep(0.2)

    # Distinct target name => SharpCap writes into a separate sub-folder.
    SharpCap.TargetName = target_name
    print("  {} -> '{}'  {:.1f}ms  {:.1f}fps  scan {:.2f}x ({:.1f}\"/s)  dur {:.1f}s".format(
          label, target_name, exposure_ms, fps, scan_multiplier, scan_speed, scan_duration))

    # The actual scan: kick off capture, slew at the FPS-matched rate for the
    # full disk-crossing time + 2× padding, then stop.
    if ENABLE_CAPTURE:
        cam.PrepareToCapture()
        cam.RunCapture()
    mount.MoveAxis(0, scan_multiplier)
    time.sleep(scan_duration)
    mount.Stop()
    if ENABLE_CAPTURE:
        cam.StopCapture()

    # How far the mount actually moved from the leading limb, so we can reverse
    # it at the fast rate to get roughly back to the start for the next scan.
    displacement = abs(ra_diff_arcsec(mount.RA, limb_ra))
    return_t     = displacement / (RETURN_MULTIPLIER * SIDEREAL)
    return displacement, return_t

# ── Build the interleaved scan schedule ───────────────────────────────────────
# Flattened list of ("unsat"/"sat", loop_index) so the main loop is a single
# pass with uniform per-scan bookkeeping (drift log, return-to-start).
schedule = []
for loop in range(NUM_LOOPS):
    schedule.append(("unsat", loop))
    for k in range(SATURATED_PER_LOOP):
        schedule.append(("sat", loop))
total_scans = len(schedule)

# ── Pre-flight info ───────────────────────────────────────────────────────────
def _est_scan_duration(fps):
    if fps <= 0:
        fps = 1.0
    ss = (PIXEL_SCALE * fps / SIDEREAL) * SIDEREAL
    return PADDED_DURATION * 2 + SOLAR_DIAMETER / ss

_unsat_fps  = cam.CurrentFrameRate
# Long-exposure fps is roughly capped by 1/exposure; use it for a rough estimate.
_sat_fps    = _unsat_fps
if SATURATED_EXPOSURE_MS > 0:
    _sat_fps = min(_unsat_fps, 1000.0 / SATURATED_EXPOSURE_MS)
_unsat_dur  = _est_scan_duration(_unsat_fps)
_sat_dur    = _est_scan_duration(_sat_fps)
# per loop: 1 unsat (full align ~15s + dur + overhead) + N sat (realign ~6s + dur + overhead)
_per_loop   = (15 + _unsat_dur + 8) + SATURATED_PER_LOOP * (6 + _sat_dur + 8)
_est_total  = NUM_LOOPS * _per_loop

print("=" * 60)
print("MLAStro SHG Corona Burst Scanner")
if not ENABLE_CAPTURE or not ENABLE_AUTO_EXP:
    flags = []
    if not ENABLE_CAPTURE:
        flags.append("CAPTURE OFF")
    if not ENABLE_AUTO_EXP:
        flags.append("AUTO-EXP OFF (fixed unsat {:.1f}ms)".format(UNSAT_EXPOSURE_SEED_MS))
    print("*** DRY RUN / MANUAL: {} ***".format(", ".join(flags)))
print("=" * 60)
print("Cadence: {} loop(s) x [1 unsat + {} sat] = {} scans".format(
      NUM_LOOPS, SATURATED_PER_LOOP, total_scans))
print("Targets: unsat='{}'  sat='{}'".format(TARGET_UNSATURATED, TARGET_SATURATED))
print("Unsat fps: {:.1f} (~{:.0f}s/scan)   Sat exp: {:.0f}ms -> ~{:.1f}fps (~{:.0f}s/scan)".format(
      _unsat_fps, _unsat_dur, SATURATED_EXPOSURE_MS, _sat_fps, _sat_dur))
print("Scale: {:.3f}\"/px   Return: {:.0f}x   Full scale: {:.0f} ADU".format(
      PIXEL_SCALE, RETURN_MULTIPLIER, full_scale()))
print("Est. total: {:.0f}s ({:.1f} min)  (Ctrl+C to abort)".format(
      _est_total, _est_total / 60))
print("=" * 60)

# ── Main scan loop ────────────────────────────────────────────────────────────
drift_log = []
session_start = time.time()
return_time = 0
sat_seen = 0   # count of saturated scans done, for DEC_RECENTER_EVERY_SAT gating

try:
    for scan_i in range(total_scans):
        kind, loop_idx = schedule[scan_i]
        scan_start = time.time()
        if kind == "sat":
            sat_seen += 1

        if kind == "unsat":
            print("\n== LOOP {}/{}  UNSATURATED  (scan {}/{}) ==".format(
                  loop_idx + 1, NUM_LOOPS, scan_i + 1, total_scans))
            # Full alignment sets the unsaturated (auto) exposure and leaves us
            # parked on the leading limb at that exposure.
            limb_ra   = do_full_alignment()
            target    = TARGET_UNSATURATED
            exposure  = _unsat_exp[0]
            label     = "Unsaturated"
        else:
            print("\n-- LOOP {}/{}  saturated  (scan {}/{}) --".format(
                  loop_idx + 1, NUM_LOOPS, scan_i + 1, total_scans))
            # do_quick_realign sets the unsaturated exposure itself before the
            # limb search (a saturated frame is unreadable by the stddev finder).
            limb_ra   = do_quick_realign()
            target    = TARGET_SATURATED
            exposure  = SATURATED_EXPOSURE_MS
            label     = "Saturated"

        if limb_ra is False:
            print("ABORTING: Could not find solar limb.")
            break

        # Log (scan, t, RA, Dec) of the leading limb (measured at the unsat
        # exposure in both cases, so positions are comparable) for end-of-run
        # drift reporting against the first scan.
        limb_dec = mount.Dec
        drift_log.append((scan_i + 1, time.time(), limb_ra, limb_dec))
        if len(drift_log) > 1:
            ref = drift_log[0]
            dt  = drift_log[-1][1] - ref[1]
            dra = ra_diff_arcsec(drift_log[-1][2], ref[2])
            ddec = (drift_log[-1][3] - ref[3]) * 3600  # mount.Dec is degrees
            if dt > 0:
                print("  Drift: RA {:+.1f}\"  Dec {:+.1f}\"  ({:.0f}s)".format(dra, ddec, dt))

        # Capture this scan (applies the capture exposure + target internally).
        displacement, return_time = run_scan(target, exposure, limb_ra, label)

        # Restore a limb-detectable exposure so the NEXT scan's realign / AE
        # starts from a sane, non-saturated value.
        if kind == "sat":
            set_exposure_ms(_unsat_exp[0])

        scan_elapsed = time.time() - scan_start
        print("  {} {:.0f}\" moved. Scan: {:.1f}s".format(
              "Captured." if ENABLE_CAPTURE else "Dry run done.",
              displacement, scan_elapsed))

        # Fast return to roughly the start position; skipped on the last scan
        # since the post-loop "Repositioning to disk center" block handles it.
        if scan_i < total_scans - 1:
            # The return slew from the trailing edge back to the leading limb
            # passes straight through disk centre at (return_time - half-disk).
            # On saturated scans (every DEC_RECENTER_EVERY_SAT), stop there to
            # re-centre Dec, then finish the return. Exposure is already unsat
            # here (restored just above), so the profile reads a clean disk.
            t_to_center = return_time - HALF_DISK_RETURN_T
            recenter = (kind == "sat" and DEC_RECENTER_EVERY_SAT > 0
                        and (sat_seen % DEC_RECENTER_EVERY_SAT == 0)
                        and t_to_center > 0.1)
            if recenter:
                mount.MoveAxis(0, -RETURN_MULTIPLIER)
                time.sleep(t_to_center)
                mount.Stop()
                time.sleep(0.3)
                print("  Re-centering Dec at disk centre...")
                center_dec()
                time.sleep(0.5)
                mount.MoveAxis(0, -RETURN_MULTIPLIER)
                time.sleep(HALF_DISK_RETURN_T)
                mount.Stop()
                time.sleep(0.5)
            else:
                mount.MoveAxis(0, -RETURN_MULTIPLIER)
                time.sleep(return_time)
                mount.Stop()
                time.sleep(0.5)

    # After all scans: park on disk centre. We were at the trailing-edge end of
    # the last scan; reverse for return_time, then re-find the leading limb and
    # step half a disk-diameter forward to the centre. Exposure is unsaturated
    # here (restored after the final saturated scan), so the limb finder works.
    print("\nRepositioning to disk center...")
    mount.MoveAxis(0, -RETURN_MULTIPLIER)
    time.sleep(return_time)
    mount.Stop()
    time.sleep(0.5)

    if find_solar_limb():
        half_t = (SOLAR_DIAMETER / 2.0) / (RETURN_MULTIPLIER * SIDEREAL)
        mount.MoveAxis(0, RETURN_MULTIPLIER)
        time.sleep(half_t)
        mount.Stop()
        print("Centered on solar disk.")

    mount.Stop()

except KeyboardInterrupt:
    # Set the abort flag so any handlers/watchers still spinning will exit
    # their wait loops on the next check_abort(). Then make a best-effort
    # attempt to stop the mount and any in-progress capture — wrapped in
    # try/except because we may be in any state (mount disconnected,
    # capture not actually running, etc.) and we never want the cleanup
    # itself to throw.
    print("\n\n*** ABORTED BY USER ***")
    _abort[0] = True
    try:
        mount.Stop()
    except:
        pass
    try:
        if cam.Capturing:
            cam.StopCapture()
    except:
        pass

# ── Session summary ───────────────────────────────────────────────────────────
total_time = time.time() - session_start

print("")
print("=" * 60)
print("SESSION COMPLETE")
print("=" * 60)
print("Scans: {}  Total: {:.0f}s ({:.1f} min)  Avg: {:.1f}s/scan".format(
      len(drift_log), total_time, total_time / 60,
      total_time / len(drift_log) if drift_log else 0))

if len(drift_log) > 1:
    ref  = drift_log[0]
    last = drift_log[-1]
    dt   = last[1] - ref[1]
    dra  = ra_diff_arcsec(last[2], ref[2])
    ddec = (last[3] - ref[3]) * 3600

    print("")
    print("POLAR ALIGNMENT DRIFT")
    print("RA  : {:+.1f}\"  ({:+.1f}\"/min)".format(dra, dra / dt * 60 if dt > 0 else 0))
    print("Dec : {:+.1f}\"  ({:+.1f}\"/min)".format(ddec, ddec / dt * 60 if dt > 0 else 0))

    # If drift exceeds 5"/min in either axis, suggest a polar-alignment tweak.
    # The classic drift-alignment heuristic: large RA drift = azimuth error;
    # large Dec drift = altitude error. The east/west and up/down hints are
    # rules of thumb for the northern hemisphere — flip them in the south.
    if dt > 0 and (abs(dra / dt * 60) > 5 or abs(ddec / dt * 60) > 5):
        if abs(dra) > abs(ddec):
            print("-> Adjust azimuth slightly {}".format(
                  "east" if dra > 0 else "west"))
        else:
            print("-> Adjust altitude slightly {}".format(
                  "up" if ddec > 0 else "down"))
    else:
        print("-> Alignment is good for solar work.")

print("=" * 60)
