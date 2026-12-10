#!/usr/bin/env python3
"""
ECMWF IFS + AIFS downloader for the AI5286 Met.3D project
=========================================================

Interactive menu:
    1  Current data      - every run of the last N days (live ECMWF server, AWS as backup)
    2  Old data (preset) - a saved past event, e.g. the Everest blizzard (Oct 2025), from the archives
    3  All data          - option 1 + every preset event
    4  Custom            - one specific date, or a date range, you type in
    5  Test sources      - check which servers have live / recent / old data (tiny download)
    6  Summary           - what is already on disk
    7  Met.3D check      - are the files readable and consistent for Met.3D?
    8  Met.3D folders    - flat folder per model/event to point Met.3D at
    0  Exit

Non-interactive (for a daily cron job):
    python3 ecmwf_downloader.py --mode current --days 3

Folder layout (one place for everything, files never duplicated):
    ai5286_data/
        data/<model>/<YYYY-MM-DD>/<HH>z/<model>_<YYYYMMDD>_<HH>z_<pl|sfc>.grib2
        data_global/...           <- only if cropping failed (never mix with data/)
        met3d/<model>_<period>/   <- links for Met.3D (option 8)
        logs/download_<date>.log
        manifest.csv              <- one line per file: what, from where, size, when

Setup:
    pip install ecmwf-opendata
    pip install eccodes           (reads/checks files and crops them to our region, ~85% smaller)
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

try:
    from ecmwf.opendata import Client
except ImportError:
    sys.exit("Missing package. Run:  pip install ecmwf-opendata")


# =============================================================================
# Configuration
# =============================================================================

@dataclass
class Config:
    """Everything you might want to change lives here."""

    root: Path = Path.home() / "ai5286_data"
    models: list[str] = field(default_factory=lambda: ["ifs", "aifs-single"])
    runs: list[int] = field(default_factory=lambda: [0, 6, 12, 18])      # start times, UTC
    max_lead_h: int = 120                                               # 5 days ahead
    step_h: int = 6                                                     # common step for IFS + AIFS
    pl_levels: list[int] = field(default_factory=lambda: [1000, 925, 850, 700, 600, 500,
                                                          400, 300, 250, 200])
    pl_params: list[str] = field(default_factory=lambda: ["u", "v", "w", "t", "q", "gh"])
    # Extra fields asked for only from some models. Older AIFS open data has geopotential
    # (z) instead of geopotential height (gh): gh = z / 9.80665. Missing fields are skipped
    # by the server with a warning, so asking for both is safe.
    pl_params_extra: dict[str, list[str]] = field(default_factory=lambda: {"aifs-single": ["z"]})
    sfc_params: list[str] = field(default_factory=lambda: ["tp", "msl", "sp"])
    crop_box: tuple[float, float, float, float] = (0, 110, 10, 50)      # lon1, lon2, lat1, lat2
    crop: bool = True
    retries: int = 2

    @property
    def steps(self) -> list[int]:
        return list(range(0, self.max_lead_h + 1, self.step_h))

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def log_dir(self) -> Path:
        return self.root / "logs"

    @property
    def manifest_path(self) -> Path:
        return self.root / "manifest.csv"


# Past events. "start/end" = when the weather happened. Runs are downloaded from
# (start - lead_days) to end, so every forecast that predicted the event is included.
PRESET_EVENTS = {
    "everest_blizzard_2025": {
        "label": "Everest / Tibetan Plateau blizzard",
        "start": dt.date(2025, 10, 3),
        "end": dt.date(2025, 10, 5),
        "lead_days": 5,
    },
    "wd_himalaya_dec2026": {
        "label": "Western disturbance, W Himalaya + Ladakh",
        "start": dt.date(2026, 12, 4),
        "end": dt.date(2026, 12, 8),
        "lead_days": 5,
    },
}

LIVE_SOURCES = ["ecmwf", "aws"]               # live server first (fast), AWS copy as backup
ARCHIVE_SOURCES = ["google", "aws", "azure"]  # older than ~3 days; AWS often throttles (SlowDown)
LIVE_WINDOW_DAYS = 3                          # ECMWF keeps roughly the last 12 runs
MODEL_ALIASES = {"aifs-single": ["aifs-single", "aifs"]}   # older archives may use "aifs"


def make_client(source: str, model: str) -> Client:
    """ecmwf-opendata retries 500x with 2-min waits by default (= hours if a server is
    down). We retry ourselves, so keep its retries short and move on to the next server."""
    try:
        return Client(source=source, model=model, resol="0p25",
                      maximum_retries=2, retry_after=10, use_server_retry_after=False)
    except TypeError:  # older package version without these options
        return Client(source=source, model=model, resol="0p25")


# =============================================================================
# Logging
# =============================================================================

def setup_logging(cfg: Config) -> logging.Logger:
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("ecmwf")
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S")
    for h in (logging.StreamHandler(sys.stdout),
              logging.FileHandler(cfg.log_dir / f"download_{dt.date.today()}.log")):
        h.setFormatter(fmt)
        log.addHandler(h)
    # the ecmwf package is chatty; keep its messages out of our screen
    logging.getLogger("ecmwf.opendata").setLevel(logging.WARNING)
    return log


# =============================================================================
# Building blocks
# =============================================================================

@dataclass(frozen=True)
class RunJob:
    """One file to download: one model, one forecast run, pressure levels or surface."""
    model: str
    date: dt.date
    run: int
    levtype: str  # "pl" or "sfc"

    @property
    def name(self) -> str:
        return f"{self.model}_{self.date:%Y%m%d}_{self.run:02d}z_{self.levtype}.grib2"

    def path(self, cfg: Config) -> Path:
        return cfg.data_dir / self.model / f"{self.date:%Y-%m-%d}" / f"{self.run:02d}z" / self.name


def grib_variables(file: Path) -> set[str] | None:
    """Short names of the variables inside a GRIB file (None if ecCodes is not available)."""
    if Met3DPrep._reader() is None:
        return None
    rows, err = Met3DPrep._grib_get("shortName", file)
    return None if err and not rows else {r[0] for r in rows if r}


G0 = 9.80665  # standard gravity, m/s^2
TEMP_SUFFIXES = (".unify.grib2", ".crop.grib2", ".tmp")   # never treated as data files


def is_data_file(f: Path) -> bool:
    return f.name.endswith(".grib2") and not f.name.endswith(TEMP_SUFFIXES)


def safe_replace(src: Path, dst: Path, tries: int = 10) -> None:
    """Path.replace, retried: on Windows, antivirus or indexing can lock a new file briefly."""
    for i in range(tries):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(1)


def grib_messages(file: Path):
    """Yield one ecCodes handle per GRIB message, read from memory.
    (eccodes' own file reader keeps the file open on Windows, which then blocks replacing it.)
    The caller must release each handle."""
    import eccodes
    data = file.read_bytes()
    off = 0
    while (start := data.find(b"GRIB", off)) >= 0:
        edition = data[start + 7]
        if edition == 2:
            length = int.from_bytes(data[start + 8:start + 16], "big")
        else:
            length = int.from_bytes(data[start + 4:start + 7], "big")
        if length <= 0 or start + length > len(data):
            break
        yield eccodes.codes_new_from_message(data[start:start + length])
        off = start + length


def unify_height(file: Path) -> str:
    """Make every pressure-level file use gh (geopotential height, m).
    Old AIFS open data only has z (geopotential, m^2/s^2): gh = z / 9.80665.
    If a file has z but no gh -> z is converted to gh. If it has both -> z is dropped.
    Needs the eccodes Python package. Returns a short note ('' = nothing changed)."""
    try:
        import eccodes
    except Exception:  # noqa: BLE001
        return "eccodes missing, z not converted (pip install eccodes)"
    names = []
    for h in grib_messages(file):
        names.append(eccodes.codes_get(h, "shortName"))
        eccodes.codes_release(h)
    if "z" not in names:
        return ""
    has_gh = "gh" in names
    tmp = file.with_name(file.name + ".tmp")
    try:
        with open(tmp, "wb") as dst:
            for h in grib_messages(file):
                try:
                    if eccodes.codes_get(h, "shortName") == "z":
                        if has_gh:
                            continue                      # duplicate information, drop it
                        values = eccodes.codes_get_values(h) / G0
                        eccodes.codes_set(h, "paramId", 156)   # 156 = gh, geopotential height
                        eccodes.codes_set_values(h, values)
                    dst.write(eccodes.codes_get_message(h))
                finally:
                    eccodes.codes_release(h)
        safe_replace(tmp, file)
    finally:
        tmp.unlink(missing_ok=True)
    return "dropped duplicate z" if has_gh else "converted z -> gh (gh = z / 9.80665)"


def remove_stale_temp_files(cfg: "Config") -> int:
    n = 0
    for tmp in list(cfg.data_dir.rglob("*")):
        if tmp.is_file() and tmp.name.endswith(TEMP_SUFFIXES):
            tmp.unlink(missing_ok=True)
            n += 1
    return n


class Manifest:
    """CSV record of every downloaded file, so the group always knows what exists."""

    FIELDS = ["file", "model", "date", "run_utc", "levtype", "source", "params",
              "size_mb", "cropped", "downloaded_at"]

    def __init__(self, path: Path):
        self.path = path
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", newline="") as f:
                csv.writer(f).writerow(self.FIELDS)

    def add(self, job: RunJob, file: Path, source: str, params: list[str], cropped: bool):
        with self.path.open("a", newline="") as f:
            csv.writer(f).writerow([
                str(file), job.model, job.date.isoformat(), f"{job.run:02d}", job.levtype,
                source, " ".join(params), round(file.stat().st_size / 1e6, 2), cropped,
                dt.datetime.now().isoformat(timespec="seconds"),
            ])


def crop_grib(file: Path, box: tuple[float, float, float, float]) -> bool:
    """Cut every message of a regular lat-lon GRIB file to box = (lon1, lon2, lat1, lat2).

    Only the grid is changed (Ni, Nj, first/last lat/lon and the values). Every other key
    (data type, accumulation info for tp, packing, ECMWF local section) is kept as it is,
    which CDO does not guarantee. Returns True if the file was changed."""
    import eccodes
    import numpy as np
    lon1, lon2, lat1, lat2 = box
    g = lambda h, k: eccodes.codes_get(h, k)  # noqa: E731
    changed = False
    tmp = file.with_name(file.name + ".tmp")
    try:
        with open(tmp, "wb") as dst:
            for h in grib_messages(file):
                try:
                    if g(h, "gridType") != "regular_ll":
                        raise ValueError(f"grid type {g(h, 'gridType')} is not regular_ll")
                    if g(h, "iScansNegatively") or g(h, "jScansPositively") \
                            or g(h, "jPointsAreConsecutive"):
                        raise ValueError("unsupported scanning mode")
                    ni, nj = g(h, "Ni"), g(h, "Nj")
                    di = g(h, "iDirectionIncrementInDegrees")
                    dj = g(h, "jDirectionIncrementInDegrees")
                    lats = g(h, "latitudeOfFirstGridPointInDegrees") - np.arange(nj) * dj
                    lons = g(h, "longitudeOfFirstGridPointInDegrees") + np.arange(ni) * di
                    rel = np.mod(lons - lon1 + 1e-6, 360.0) - 1e-6     # distance east of lon1
                    ii = np.where(rel <= (lon2 - lon1) + 1e-6)[0]
                    jj = np.where((lats >= lat1 - 1e-6) & (lats <= lat2 + 1e-6))[0]
                    if ii.size == 0 or jj.size == 0:
                        raise ValueError("crop region is outside the grid")
                    if np.any(np.diff(ii) != 1):
                        raise ValueError("crop region crosses the grid's longitude seam")
                    if ii.size != ni or jj.size != nj:
                        vals = eccodes.codes_get_values(h).reshape(nj, ni)
                        sub = vals[jj[0]:jj[-1] + 1, ii[0]:ii[-1] + 1]
                        lo_first = float(np.mod(lons[ii[0]], 360.0))          # GRIB2 stores 0..360
                        lo_last = float(np.mod(lo_first + (sub.shape[1] - 1) * di, 360.0))
                        eccodes.codes_set(h, "Ni", int(sub.shape[1]))
                        eccodes.codes_set(h, "Nj", int(sub.shape[0]))
                        eccodes.codes_set(h, "latitudeOfFirstGridPointInDegrees", float(lats[jj[0]]))
                        eccodes.codes_set(h, "latitudeOfLastGridPointInDegrees", float(lats[jj[-1]]))
                        eccodes.codes_set(h, "longitudeOfFirstGridPointInDegrees", lo_first)
                        eccodes.codes_set(h, "longitudeOfLastGridPointInDegrees", lo_last)
                        eccodes.codes_set_values(h, sub.ravel())
                        changed = True
                    dst.write(eccodes.codes_get_message(h))
                finally:
                    eccodes.codes_release(h)
        if changed:
            safe_replace(tmp, file)
    finally:
        tmp.unlink(missing_ok=True)
    return changed


class Cropper:
    """Cuts global files down to our region with ecCodes (pip install eccodes).
    Works on Windows and Linux and keeps all GRIB metadata intact."""

    def __init__(self, cfg: Config, log: logging.Logger):
        try:
            import eccodes  # noqa: F401
            have_eccodes = True
        except Exception:  # noqa: BLE001
            have_eccodes = False
        self.enabled = cfg.crop and have_eccodes
        self.box = cfg.crop_box
        self.log = log
        if cfg.crop and not have_eccodes:
            log.info("eccodes missing -> files stay global (pip install eccodes)")

    def crop(self, file: Path) -> bool:
        if not self.enabled:
            return False
        try:
            crop_grib(file, self.box)
            return True
        except Exception as e:  # noqa: BLE001
            self.log.info(f"   crop failed, keeping global file ({str(e)[:150]})")
            return False


class Downloader:
    """Downloads RunJobs, trying several servers, skipping files that already exist."""

    def __init__(self, cfg: Config, log: logging.Logger):
        self.cfg = cfg
        self.log = log
        self.manifest = Manifest(cfg.manifest_path)
        self.cropper = Cropper(cfg, log)
        self.stats = {"ok": 0, "skipped": 0, "failed": 0, "incomplete": 0}

    # ---- choose servers depending on how old the run is
    @staticmethod
    def sources_for(date: dt.date) -> list[str]:
        age = (dt.datetime.now(dt.timezone.utc).date() - date).days
        return LIVE_SOURCES if age <= LIVE_WINDOW_DAYS else ARCHIVE_SOURCES

    def _request(self, job: RunJob, params: list[str], target: Path) -> dict:
        req = dict(date=f"{job.date:%Y%m%d}", time=job.run, step=self.cfg.steps,
                   type="fc", levtype=job.levtype, param=params, target=str(target))
        if job.model != "ifs":
            # AIFS always uses stream "oper". For IFS we let the package choose: before
            # 2026-05-12 the 06/18 UTC IFS runs were stored under a different stream (scda).
            req["stream"] = "oper"
        if job.levtype == "pl":
            req["levelist"] = self.cfg.pl_levels
        return req

    def _try(self, job: RunJob, source: str, params: list[str], target: Path) -> tuple[bool, str]:
        last_err = ""
        for model_name in MODEL_ALIASES.get(job.model, [job.model]):
            for attempt in range(self.cfg.retries + 1):
                try:
                    make_client(source, model_name).retrieve(
                        **self._request(job, params, target))
                    if target.exists() and target.stat().st_size > 0:
                        return True, ""
                    last_err = "empty file"
                except Exception as e:  # noqa: BLE001  (server says "not found", timeouts, ...)
                    last_err = str(e).splitlines()[0][:150] if str(e) else type(e).__name__
                    if "404" in last_err or "not found" in last_err.lower():
                        break  # file does not exist there, retrying won't help
                    time.sleep(2 * (attempt + 1))
                target.unlink(missing_ok=True)
        return False, last_err

    def global_path(self, job: RunJob) -> Path:
        """Where a file goes if cropping failed: kept apart, because Met.3D needs every
        file of a dataset to cover the same area."""
        return self.cfg.root / "data_global" / job.path(self.cfg).relative_to(self.cfg.data_dir)

    def download(self, job: RunJob) -> str:
        final = job.path(self.cfg)
        for existing in (final, self.global_path(job)):
            if existing.exists() and existing.stat().st_size > 0:
                self.stats["skipped"] += 1
                return "skipped"
        final.parent.mkdir(parents=True, exist_ok=True)
        part = final.with_suffix(".part")

        wanted = self.cfg.sfc_params if job.levtype == "sfc" else self.cfg.pl_params
        params = wanted if job.levtype == "sfc" else \
            wanted + self.cfg.pl_params_extra.get(job.model, [])
        errors = []
        for source in self.sources_for(job.date):
            ok, err = self._try(job, source, params, part)
            if not ok:
                errors.append(f"{source}: {err}")
                continue
            part.replace(final)
            if job.levtype == "pl":
                note = unify_height(final)
                if note:
                    self.log.info(f"   FIX  {job.name}: {note}")
            present = grib_variables(final)        # what is really inside (None = can't read)
            cropped = self.cropper.crop(final)
            if self.cropper.enabled and not cropped:
                moved = self.global_path(job)
                moved.parent.mkdir(parents=True, exist_ok=True)
                final.replace(moved)
                final = moved
                self.log.info("   crop failed -> stored in data_global/ so cropped "
                              "and global files never mix in one Met.3D dataset")
            self.manifest.add(job, final, source,
                              sorted(present) if present is not None else params, cropped)
            self.stats["ok"] += 1
            self.log.info(f"   OK   {job.name}  <- {source}  {final.stat().st_size / 1e6:.1f} MB")
            if present is not None:
                missing = [v for v in wanted if v not in present]
                if missing:
                    self.stats["incomplete"] += 1
                    hint = ("  (z is there instead: gh = z / 9.80665)"
                            if "gh" in missing and "z" in present else "")
                    self.log.info(f"   NOTE {job.name} has no: {' '.join(missing)}{hint}")
            return "ok"
        self.stats["failed"] += 1
        self.log.info(f"   FAIL {job.name}  ({errors[-1] if errors else 'unknown'})")
        return "failed"

    def run_jobs(self, jobs: list[RunJob]):
        self.stats = {"ok": 0, "skipped": 0, "failed": 0, "incomplete": 0}
        if self.cfg.data_dir.exists():
            remove_stale_temp_files(self.cfg)
        self.log.info(f"{len(jobs)} files to check  "
                      f"({len(jobs) // 2} model runs x pressure-level + surface)")
        for i, job in enumerate(jobs, 1):
            self.log.info(f"[{i}/{len(jobs)}] {job.model} {job.date} {job.run:02d}z {job.levtype}")
            self.download(job)
        s = self.stats
        self.log.info(f"Done: {s['ok']} downloaded, {s['skipped']} already there, "
                      f"{s['failed']} failed. Data in {self.cfg.data_dir}")
        if s["incomplete"]:
            self.log.info(f"      {s['incomplete']} file(s) lack some variables, see NOTE lines")


class JobPlanner:
    """Turns 'what the user wants' into a list of RunJobs."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def for_dates(self, start: dt.date, end: dt.date) -> list[RunJob]:
        now = dt.datetime.now(dt.timezone.utc)
        jobs, day = [], start
        while day <= end:
            for run in self.cfg.runs:
                run_time = dt.datetime.combine(day, dt.time(run), dt.timezone.utc)
                if run_time + dt.timedelta(hours=8) > now:   # run not published yet
                    continue
                for model in self.cfg.models:
                    for levtype in ("pl", "sfc"):
                        jobs.append(RunJob(model, day, run, levtype))
            day += dt.timedelta(days=1)
        return jobs

    def current(self, days: int) -> list[RunJob]:
        today = dt.datetime.now(dt.timezone.utc).date()
        return self.for_dates(today - dt.timedelta(days=days), today)

    def event(self, key: str) -> list[RunJob]:
        ev = PRESET_EVENTS[key]
        return self.for_dates(ev["start"] - dt.timedelta(days=ev["lead_days"]), ev["end"])


class SourceTester:
    """Downloads one tiny field per source/model/date to see what is available."""

    def __init__(self, log: logging.Logger):
        self.log = log

    def _probe(self, source: str, model: str, date: dt.date, run: int) -> str:
        err = "empty file"
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "probe.grib2"
            for model_name in MODEL_ALIASES.get(model, [model]):
                try:
                    make_client(source, model_name).retrieve(
                        date=f"{date:%Y%m%d}", time=run, step=0, type="fc",
                        stream="oper", levtype="sfc", param="msl", target=str(target))
                    if target.exists() and target.stat().st_size > 0:
                        return "YES" if model_name == model else f"YES ({model_name})"
                except Exception as e:  # noqa: BLE001
                    err = str(e).splitlines()[0][:40] if str(e) else type(e).__name__
            return f"no  ({err})"

    def run(self, old_date: dt.date):
        today = dt.datetime.now(dt.timezone.utc).date()
        checks = [("live (today 00z)", today),
                  ("recent (3 days ago)", today - dt.timedelta(days=3)),
                  (f"old ({old_date})", old_date)]
        self.log.info("Testing sources with one tiny field (mean sea level pressure, step 0) ...")
        self.log.info(f"{'what':24s} {'source':8s} {'IFS':28s} AIFS")
        for label, date in checks:
            sources = LIVE_SOURCES if label.startswith(("live", "recent")) else ARCHIVE_SOURCES
            for src in sources:
                ifs = self._probe(src, "ifs", date, 0)
                aifs = self._probe(src, "aifs-single", date, 0)
                self.log.info(f"{label:24s} {src:8s} {ifs:28s} {aifs}")


class Met3DPrep:
    """Checks files against Met.3D's GRIB rules and builds flat folders for loading.

    Met.3D rules (met3d.readthedocs.io, 'Gridded data'): regular lon-lat grid only,
    pressure or hybrid levels, forecast/analysis messages, the SAME level list for every
    3-D field and the SAME horizontal area for every message in a dataset, and write
    access to the folder (Met.3D writes index files next to the GRIB files).
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def files(self, model: str, levtype: str | None = None,
              start: dt.date | None = None, end: dt.date | None = None) -> list[Path]:
        pattern = f"*_{levtype}.grib2" if levtype else "*.grib2"
        out = []
        for f in sorted(x for x in (self.cfg.data_dir / model).rglob(pattern) if is_data_file(x)):
            day = dt.date.fromisoformat(f.parent.parent.name)
            if (start is None or day >= start) and (end is None or day <= end):
                out.append(f)
        return out

    @staticmethod
    def _reader() -> str | None:
        """'cli' (grib_get program, Linux), 'python' (pip install eccodes, works on Windows)."""
        if shutil.which("grib_get"):
            return "cli"
        try:
            import eccodes  # noqa: F401
            return "python"
        except Exception:  # noqa: BLE001  (not installed, or library missing)
            return None

    @staticmethod
    def _grib_get(keys: str, file: Path) -> tuple[list[list[str]], str]:
        if shutil.which("grib_get"):
            res = subprocess.run(["grib_get", "-p", keys, str(file)],
                                 capture_output=True, text=True)
            return [l.split() for l in res.stdout.splitlines() if l.strip()], res.stderr.strip()
        import eccodes
        rows = []
        try:
            for h in grib_messages(file):
                try:
                    rows.append([str(eccodes.codes_get(h, k)) for k in keys.split(",")])
                finally:
                    eccodes.codes_release(h)
        except Exception as e:  # noqa: BLE001
            return rows, str(e)
        return rows, ""

    def check(self, model: str) -> None:
        if self._reader() is None:
            print("ecCodes missing ->  pip install eccodes   (Linux also: sudo apt install libeccodes-tools)")
            return
        files = self.files(model)
        if not files:
            print(f"No {model} files yet.")
            return
        grids, levtypes, datatypes, sizes, errors = set(), set(), set(), set(), []
        levels_per_var: dict[str, set[tuple]] = {}
        vars_per_file: dict[str, list[set]] = {"pl": [], "sfc": []}
        for f in files:
            rows, err = self._grib_get("gridType,typeOfLevel,dataType,Ni,Nj,shortName,level", f)
            if err or not rows:
                errors.append(f"{f.name}: {err[:100] or 'no messages'}")
                continue
            per_var: dict[str, set] = {}
            vars_per_file["sfc" if f.name.endswith("_sfc.grib2") else "pl"].append(
                {r[5] for r in rows})
            for g, tl, dtp, ni, nj, var, lev in rows:
                grids.add(g); levtypes.add(tl); datatypes.add(dtp); sizes.add((ni, nj))
                if tl == "isobaricInhPa":
                    per_var.setdefault(var, set()).add(int(lev))
            for var, levs in per_var.items():
                levels_per_var.setdefault(var, set()).add(tuple(sorted(levs)))

        def line(ok: bool, text: str):
            print(f"  [{'OK ' if ok else 'BAD'}] {text}")

        print(f"\nMet.3D check for {model}: {len(files)} files")
        line(not errors, f"files readable by ecCodes"
             + (f" -> {len(errors)} unreadable, e.g. {errors[0]}" if errors else ""))
        line(grids == {"regular_ll"}, f"grid type: {sorted(grids)} (must be regular_ll)")
        line(len(sizes) == 1, f"same horizontal area in all files: {sorted(sizes)} (Ni x Nj)")
        line(datatypes <= {"fc", "an", "cf", "pf"}, f"data types: {sorted(datatypes)}")
        print(f"  [i]   level types: {sorted(levtypes)}")
        for kind, sets in vars_per_file.items():
            if not sets:
                continue
            everywhere = set.intersection(*sets)
            partial = set.union(*sets) - everywhere
            print(f"  [i]   {kind} variables in every file: {' '.join(sorted(everywhere))}")
            line(not partial, f"{kind} variables present in all files"
                 + (f" -> only in some: {' '.join(sorted(partial))}" if partial else ""))
        bad = {v: s for v, s in levels_per_var.items() if len(s) > 1}
        line(not bad, "same pressure levels for every variable at every time"
             + (f" -> differs for {sorted(bad)}" if bad else ""))
        if errors and any("aec" in e.lower() or "ccsds" in e.lower() for e in errors):
            print("  Hint: CCSDS-compressed GRIB needs ecCodes built with AEC "
                  "(conda-forge eccodes has it).")

    def build_links(self, model: str, start: dt.date | None, end: dt.date | None) -> Path:
        """One flat, writable folder per model (and period) full of links to the GRIB files.
        In Met.3D: data directory = this folder, file filter = *.grib2"""
        tag = f"{start}_{end}" if start else "all"
        target = self.cfg.root / "met3d" / f"{model}_{tag}"
        target.mkdir(parents=True, exist_ok=True)
        for old in target.glob("*.grib2"):
            old.unlink()          # only links/copies live here, the originals stay in data/
        n, how = 0, "linked"
        for f in self.files(model, start=start, end=end):
            dest = target / f.name
            try:
                dest.symlink_to(f.resolve())          # Linux / macOS
            except OSError:
                try:
                    os.link(f, dest)                  # Windows without admin rights: hard link
                    how = "hard-linked"
                except OSError:
                    shutil.copy2(f, dest)             # different drive: plain copy
                    how = "copied"
            n += 1
        print(f"  {n} files {how} into {target}")
        return target


def crop_existing(cfg: Config, cropper: "Cropper", log: logging.Logger) -> None:
    """Crop files that were downloaded global (e.g. with --no-crop or before eccodes was installed).
    Crops ALL global files, so data/ stays consistent for Met.3D."""
    if not cropper.enabled:
        log.info("Needs the eccodes package (pip install eccodes). Nothing done.")
        return
    files = sorted(f for f in cfg.data_dir.rglob("*.grib2") if is_data_file(f))
    done = 0
    for f in files:
        rows, _ = Met3DPrep._grib_get("Ni", f) if Met3DPrep._reader() else ([["1440"]], "")
        if rows and rows[0] and rows[0][0] == "1440":       # global 0.25 deg file
            before = f.stat().st_size / 1e6
            if cropper.crop(f):
                done += 1
                log.info(f"   cropped {f.name}: {before:.0f} -> {f.stat().st_size / 1e6:.0f} MB")
    log.info(f"Cropped {done} of {len(files)} files to {cfg.crop_box} (lon1, lon2, lat1, lat2)")


def disk_summary(cfg: Config) -> str:
    if not cfg.data_dir.exists():
        return "Nothing downloaded yet."
    lines = []
    for model_dir in sorted(p for p in cfg.data_dir.iterdir() if p.is_dir()):
        files = [f for f in model_dir.rglob("*.grib2") if is_data_file(f)]
        days = sorted({f.parent.parent.name for f in files})
        size = sum(f.stat().st_size for f in files) / 1e9
        span = f"{days[0]} -> {days[-1]}" if days else "-"
        lines.append(f"  {model_dir.name:12s} {len(files):4d} files  {size:6.2f} GB  {span}")
    return "\n".join(lines) or "Nothing downloaded yet."


# =============================================================================
# Interactive menu
# =============================================================================

class Menu:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.log = setup_logging(cfg)
        self.planner = JobPlanner(cfg)
        self.downloader = Downloader(cfg, self.log)

    # ---- small input helpers
    @staticmethod
    def ask(prompt: str, default: str = "") -> str:
        val = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
        return val or default

    def ask_date(self, prompt: str, default: str = "") -> dt.date:
        while True:
            raw = self.ask(f"{prompt} (YYYY-MM-DD)", default)
            try:
                return dt.date.fromisoformat(raw)
            except ValueError:
                print("  Please type a date like 2025-10-03")

    def ask_int(self, prompt: str, default: int) -> int:
        while True:
            try:
                return int(self.ask(prompt, str(default)))
            except ValueError:
                print("  Please type a number")

    def ask_options(self):
        """Optional tweaks before downloading."""
        if self.ask("Change models / runs / lead time? (y/n)", "n").lower() != "y":
            return
        m = self.ask("Models: 1=both  2=IFS only  3=AIFS only", "1")
        self.cfg.models = {"2": ["ifs"], "3": ["aifs-single"]}.get(m, ["ifs", "aifs-single"])
        r = self.ask("Runs: 1=all four (00/06/12/18)  2=only 00+12", "1")
        self.cfg.runs = [0, 12] if r == "2" else [0, 6, 12, 18]
        self.cfg.max_lead_h = self.ask_int("Max lead time in hours (multiple of 6)", 120)

    def confirm_and_run(self, jobs: list[RunJob], what: str):
        if not jobs:
            print("No runs in that period (or not published yet).")
            return
        runs = len(jobs) // 2
        per_run_gb = 1.0 * len(self.cfg.steps) / 21          # ~1 GB for a global 0-120 h run
        est = runs * per_run_gb * (0.08 if self.downloader.cropper.enabled else 1.0)
        print(f"\n{what}: {runs} model runs ({len(jobs)} files), "
              f"rough size ~{est:.1f} GB on disk. Existing files are skipped.")
        if self.ask("Start? (y/n)", "y").lower() == "y":
            self.downloader.run_jobs(jobs)

    # ---- menu actions
    def current(self):
        days = self.ask_int("How many days back? (live server keeps ~3)", 3)
        self.ask_options()
        self.confirm_and_run(self.planner.current(days), f"Current data, last {days} days")

    def old(self):
        keys = list(PRESET_EVENTS)
        for i, k in enumerate(keys, 1):
            ev = PRESET_EVENTS[k]
            print(f"  {i}. {ev['label']}  ({ev['start']} -> {ev['end']}, "
                  f"+ runs from {ev['lead_days']} days before)")
        idx = self.ask_int("Which event", 1) - 1
        if not 0 <= idx < len(keys):
            print("Invalid choice.")
            return
        self.ask_options()
        self.confirm_and_run(self.planner.event(keys[idx]), PRESET_EVENTS[keys[idx]]["label"])

    def all_data(self):
        days = self.ask_int("Current data: how many days back?", 3)
        self.ask_options()
        jobs = self.planner.current(days)
        for k in PRESET_EVENTS:
            jobs += self.planner.event(k)
        jobs = sorted(set(jobs), key=lambda j: (j.date, j.run, j.model, j.levtype))
        self.confirm_and_run(jobs, "All data (current + every preset event)")

    def custom(self):
        kind = self.ask("1 = one date   2 = date range   3 = event (adds runs before it)", "1")
        if kind == "1":
            d = self.ask_date("Date")
            start, end = d, d
        elif kind == "2":
            start = self.ask_date("Start date")
            end = self.ask_date("End date")
        else:
            ev_start = self.ask_date("Event start")
            end = self.ask_date("Event end", ev_start.isoformat())
            lead = self.ask_int("Also download runs from how many days before?", 5)
            start = ev_start - dt.timedelta(days=lead)
        if end < start:
            start, end = end, start
        self.ask_options()
        self.confirm_and_run(self.planner.for_dates(start, end), f"Custom {start} -> {end}")

    def test(self):
        old = self.ask_date("Old date to test on the archives", "2025-10-02")
        SourceTester(self.log).run(old)

    def met3d_check(self):
        prep = Met3DPrep(self.cfg)
        for model in self.cfg.models:
            prep.check(model)

    def met3d_prep(self):
        prep = Met3DPrep(self.cfg)
        start = end = None
        if self.ask("Only a date range (e.g. one event)? (y/n)", "y").lower() == "y":
            start = self.ask_date("Start date")
            end = self.ask_date("End date", start.isoformat())
        print("Building Met.3D folders (links, no extra disk space):")
        for model in self.cfg.models:
            prep.build_links(model, start, end)
        print("In Met.3D: File > New dataset > directory = one of these folders, "
              "file filter = *.grib2, type = GRIB.\nLoad IFS and AIFS as two separate datasets.")

    def loop(self):
        actions = {"1": self.current, "2": self.old, "3": self.all_data,
                   "4": self.custom, "5": self.test,
                   "6": lambda: print(disk_summary(self.cfg)),
                   "7": self.met3d_check, "8": self.met3d_prep}
        while True:
            print(f"""
==============  ECMWF IFS + AIFS downloader  ==============
 Data folder: {self.cfg.data_dir}
 1  Current data (last few days, live server)
 2  Old data (preset events, from archives)
 3  All data (current + all presets)
 4  Custom date / date range / event
 5  Test sources (live, recent, old on AWS)
 6  Summary of what is downloaded
 7  Check Met.3D compatibility of downloaded files
 8  Prepare Met.3D folders (one folder per model / event)
 0  Exit""")
            choice = self.ask("Choose", "5")
            if choice == "0":
                break
            action = actions.get(choice)
            if action is None:
                print("Unknown option.")
                continue
            try:
                action()
            except KeyboardInterrupt:
                print("\nStopped. Already downloaded files are kept; run again to continue.")


# =============================================================================
# Entry point
# =============================================================================

def main():
    p = argparse.ArgumentParser(
        description="ECMWF IFS + AIFS downloader (AI5286). No --mode = interactive menu.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  py ecmwf_downloader.py --mode test
  py ecmwf_downloader.py --mode date --date 2026-12-05 --runs 0 12 --lead 24
  py ecmwf_downloader.py --mode current --days 3
  py ecmwf_downloader.py --mode event --event wd_himalaya_dec2026 --runs 0 12
  py ecmwf_downloader.py --mode range --start 2025-10-01 --end 2025-10-05 --models ifs
  py ecmwf_downloader.py --mode summary | check | prep
  py ecmwf_downloader.py --mode crop      (shrink global files to the study region)
  py ecmwf_downloader.py --mode fix       (convert old AIFS z -> gh in existing files)""")
    p.add_argument("--mode", choices=["test", "current", "date", "range", "event",
                                      "summary", "check", "prep", "crop", "fix"],
                   help="what to do (leave out for the menu)")
    p.add_argument("--days", type=int, default=3, help="days back for --mode current (default 3)")
    p.add_argument("--date", type=dt.date.fromisoformat, help="YYYY-MM-DD for --mode date")
    p.add_argument("--start", type=dt.date.fromisoformat, help="YYYY-MM-DD for --mode range/prep")
    p.add_argument("--end", type=dt.date.fromisoformat, help="YYYY-MM-DD for --mode range/prep")
    p.add_argument("--event", choices=list(PRESET_EVENTS), help="preset for --mode event")
    p.add_argument("--old-date", type=dt.date.fromisoformat, default=dt.date(2025, 10, 2),
                   help="archive date for --mode test (default 2025-10-02)")
    p.add_argument("--models", nargs="+", choices=["ifs", "aifs-single"],
                   help="default: both")
    p.add_argument("--runs", nargs="+", type=int, choices=[0, 6, 12, 18],
                   help="forecast start times UTC (default: 0 6 12 18)")
    p.add_argument("--lead", type=int, help="max lead time in hours, multiple of 6 (default 120)")
    p.add_argument("--root", type=Path, help="data folder (default ~/ai5286_data)")
    p.add_argument("--no-crop", action="store_true", help="keep global files")
    p.add_argument("--yes", "-y", action="store_true", help="(kept for scripts; commands never ask)")
    a = p.parse_args()

    cfg = Config()
    if a.root:
        cfg.root = a.root
    if a.no_crop:
        cfg.crop = False
    if a.models:
        cfg.models = a.models
    if a.runs:
        cfg.runs = sorted(a.runs)
    if a.lead:
        if a.lead % cfg.step_h:
            p.error("--lead must be a multiple of 6")
        cfg.max_lead_h = a.lead

    if not a.mode:
        Menu(cfg).loop()
        return

    log = setup_logging(cfg)
    planner, dl = JobPlanner(cfg), Downloader(cfg, log)
    if a.mode == "test":
        SourceTester(log).run(a.old_date)
    elif a.mode == "current":
        dl.run_jobs(planner.current(a.days))
    elif a.mode == "date":
        if not a.date:
            p.error("--mode date needs --date YYYY-MM-DD")
        dl.run_jobs(planner.for_dates(a.date, a.date))
    elif a.mode == "range":
        if not (a.start and a.end):
            p.error("--mode range needs --start and --end")
        dl.run_jobs(planner.for_dates(min(a.start, a.end), max(a.start, a.end)))
    elif a.mode == "event":
        dl.run_jobs(planner.event(a.event or next(iter(PRESET_EVENTS))))
    elif a.mode == "summary":
        print(disk_summary(cfg))
    elif a.mode == "check":
        for model in cfg.models:
            Met3DPrep(cfg).check(model)
    elif a.mode == "prep":
        for model in cfg.models:
            Met3DPrep(cfg).build_links(model, a.start, a.end)
    elif a.mode == "crop":
        crop_existing(cfg, dl.cropper, log)
    elif a.mode == "fix":
        stale = remove_stale_temp_files(cfg)
        if stale:
            log.info(f"   removed {stale} leftover temp file(s)")
        n = 0
        for f in sorted(f for f in cfg.data_dir.rglob("*_pl.grib2") if is_data_file(f)):
            note = unify_height(f)
            if note:
                n += 1
                log.info(f"   FIX  {f.name}: {note}")
        log.info(f"Height variable unified (gh everywhere): {n} file(s) changed")


if __name__ == "__main__":
    main()
