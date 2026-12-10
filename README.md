# AI5286 ECMWF downloader: IFS vs AIFS forecast data for Met.3D

A Python tool that downloads, checks and organises ECMWF **IFS** (physics-based) and **AIFS** (AI-based) forecasts so they can be compared in [Met.3D](https://met3d.readthedocs.io).

It was built for the course project *Stress-Testing Weather Models on the Tibetan Plateau* in **AI5286 Interactive Visualization for Weather Forecasting** (Hochschule Fulda, winter 2026/27).

## Features

- **Live and archived data**: recent runs come from ECMWF's own server, which keeps about 3 days. Older runs come from the cloud copies (Google Cloud, AWS, Azure). The script picks the server from the age of the data and falls back to the next one if a server fails.
- **Only what you need**: ECMWF publishes index files, so only the selected variables, levels and time steps are downloaded, not whole files.
- **Resumable**: files already on disk are skipped. You can stop with Ctrl+C and run the same command again.
- **Consistent variables**: older AIFS open data has geopotential `z` instead of geopotential height `gh`. The script converts it with `gh = z / 9.80665`, so both models always contain the same variables.
- **Met.3D check**: verifies the rules Met.3D needs (regular lon-lat grid, same area, same levels and same variables in every file) and builds one folder per model to load.
- **Records everything**: `manifest.csv` lists every file with its source, variables and size, and a log file is written for each day.
- **Crops to the study region**: only the grid is cut (about 85% smaller); every other piece of GRIB metadata stays as ECMWF wrote it. Works on Windows and Linux.

## Installation

Python 3.10 or newer is required.

```bash
pip install -r requirements.txt
```

## Quick start

```bash
# 1. Check which servers have live, recent and old data (downloads one tiny field)
python ecmwf_downloader.py --mode test

# 2. Small test download: one day, 00 and 12 UTC runs, 24 h ahead
python ecmwf_downloader.py --mode date --date 2026-12-05 --runs 0 12 --lead 24

# 3. Check that the files meet Met.3D's rules
python ecmwf_downloader.py --mode check
```

On Windows, use `py` instead of `python`. Add `--root <folder>` to choose where data is stored. The default is `~/ai5286_data`.

Run without `--mode` to get an interactive menu.

## Commands

| Mode | What it does | Example |
|---|---|---|
| `test` | Checks which servers have data for today, 3 days ago and an old date | `--mode test --old-date 2025-10-02` |
| `current` | Every run of the last N days | `--mode current --days 3` |
| `date` | Every run of one day | `--mode date --date 2025-10-02` |
| `range` | Every run in a date range | `--mode range --start 2025-10-01 --end 2025-10-05` |
| `event` | A preset event, plus the runs from 5 days before it | `--mode event --event everest_blizzard_2025` |
| `summary` | What is on disk | `--mode summary` |
| `check` | Met.3D compatibility check | `--mode check` |
| `prep` | Builds one folder per model (and period) for Met.3D | `--mode prep --start 2025-09-28 --end 2025-10-05` |
| `fix` | Converts `z` to `gh` in files already downloaded | `--mode fix` |
| `crop` | Crops files that are still global to the study region | `--mode crop` |

Options for the download modes:

| Option | Meaning | Default |
|---|---|---|
| `--models ifs aifs-single` | Which models | both |
| `--runs 0 6 12 18` | Forecast start times (UTC) | all four |
| `--lead 120` | Hours ahead, a multiple of 6 | 120 |
| `--root PATH` | Data folder | `~/ai5286_data` |
| `--no-crop` | Keep files global | off |

### Preset events

| Key | Event | Dates |
|---|---|---|
| `everest_blizzard_2025` | Everest / Tibetan Plateau blizzard | 3 to 5 Oct 2025 |
| `wd_himalaya_dec2026` | Western disturbance over the Western Himalaya and Ladakh | 4 to 8 Dec 2026 |

To add an event, add an entry to `PRESET_EVENTS` in `ecmwf_downloader.py`.

## Output

```
ai5286_data/
├── data/
│   ├── ifs/2025-10-02/00z/
│   │   ├── ifs_20251002_00z_pl.grib2     # pressure levels: u v w t q gh
│   │   └── ifs_20251002_00z_sfc.grib2    # surface: tp msl sp
│   └── aifs-single/...                    # same structure
├── data_global/      # only if cropping failed (never mixed with cropped files)
├── met3d/            # one folder per model and period, created by --mode prep
├── manifest.csv      # one row per file: model, date, run, source, variables, size
└── logs/
```

Each file holds one forecast run with all of its time steps.

## Data

| | |
|---|---|
| Source | [ECMWF Open Data](https://www.ecmwf.int/en/forecasts/datasets/open-data), via ECMWF, Google Cloud, AWS and Azure |
| Models | IFS (`ifs`) and AIFS Single (`aifs-single`) |
| Grid | Regular latitude-longitude, 0.25° |
| Runs | 00, 06, 12 and 18 UTC |
| Steps | 0 to 120 h, every 6 h (the steps both models share) |
| Pressure levels | 1000, 925, 850, 700, 600, 500, 400, 300, 250, 200 hPa |
| Pressure-level variables | `u`, `v` (wind), `w` (vertical velocity), `t` (temperature), `q` (specific humidity), `gh` (geopotential height) |
| Surface variables | `tp` (total precipitation), `msl` (mean sea-level pressure), `sp` (surface pressure) |
| Format | GRIB2 |
| Crop region | 0° to 110°E, 10° to 50°N (0.25° grid: 441 × 161 points) |

To change the variables, levels or region, edit the `Config` class at the top of the script.

### Things to know about the data

- **Retention**: ECMWF's own server keeps only the most recent 12 runs, about 2 to 3 days. Older data comes from the cloud copies, which keep a long archive.
- **Older 06/18 UTC IFS runs**: before 12 May 2026 these are stored under a different stream (`scda`). The `ecmwf-opendata` package handles this automatically.
- **Older AIFS**: has `z` instead of `gh`. It is converted automatically and logged as a `FIX` line.
- **Precipitation**: `tp` is accumulated from the start of the forecast. For 6-hourly totals, subtract consecutive steps.
- **Compression**: the files use CCSDS compression. Met.3D's ecCodes needs AEC support to read them (the conda-forge build has it).
- **Size**: global, roughly 150 to 230 MB per model run for 24 h ahead (about 1 GB for 120 h). Cropped, about 15% of that.
- **Why not CDO for cropping**: CDO failed on ECMWF's accumulated precipitation (`tp`) and changed the data type of AIFS files, which Met.3D needs. The script therefore crops with ecCodes and changes only the grid.

## Loading the data in Met.3D

1. Run `--mode check`. Every line should be `[OK ]`.
2. Run `--mode prep` with the period you want.
3. In Met.3D, choose File > New dataset. Select one of the `met3d/` folders, set the file filter to `*.grib2` and the type to GRIB.
4. Load IFS and AIFS as two separate datasets.

## Troubleshooting

| Message | Meaning |
|---|---|
| `eccodes missing -> files stay global` | Run `pip install eccodes`, then `--mode crop`. |
| `503 Service Unavailable` or `SlowDown` | The server is busy. The script retries and then moves to the next server. |
| `No index entries for param=gh` | Older AIFS has no `gh`. The `z` field is converted automatically. |
| `NOTE ... has no: ...` | A variable is missing from that file. Check it with `--mode check`. |
| `FAIL ...` | No server had the file. Check the date, or whether the run has been published yet. |

## Code structure

| Part | Role |
|---|---|
| `Config` | All settings in one place |
| `RunJob` | One file to download (model, date, run, levels or surface) |
| `JobPlanner` | Turns a request into a list of `RunJob`s |
| `Downloader` | Chooses servers, downloads, retries, skips existing files, fixes and verifies |
| `Cropper`, `crop_grib` | Crops files to the region with ecCodes, keeping all other metadata |
| `Manifest` | Writes `manifest.csv` |
| `SourceTester` | `--mode test` |
| `Met3DPrep` | Met.3D compatibility check and folders |
| `unify_height`, `grib_messages` | `z` to `gh` conversion, and reading GRIB files without locking them on Windows |
| `Menu`, `main` | Interactive menu and command line |

## Data licence and attribution

The forecast data is © ECMWF and published under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Credit ECMWF in any work that uses it. The data itself is not part of this repository.

## Use of AI

This script was developed with the help of an AI assistant (Claude). It was tested on real downloads and reviewed by the project team, in line with the course rules on transparent AI use.
