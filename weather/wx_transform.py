# wx_transform.py
#
# Raw Open-Meteo JSON → data/weather/parquet/hourly.parquet.
#
# A full rebuild every time. ~650 small JSON files flatten in well under a
# second, so there is no incremental path to get wrong.

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

import wx_archive
from open_meteo import HOURLY_VARIABLES
from schemas.weather_schemas import hourly as HOURLY_SCHEMA


def rows_from_raw(raw: dict) -> list[dict]:
    """
    Flatten one archived file into hourly rows.

    The cell comes from the archived request, not the response: the response's
    latitude/longitude are the model grid point, which is kept separately as
    grid_lat/grid_lon.
    """
    req, resp = raw["request"], raw["response"]
    hourly = resp["hourly"]
    rows = []
    for i, t in enumerate(hourly["time"]):
        row = {
            "cell_lat": req["cell_lat"],
            "cell_lon": req["cell_lon"],
            # timezone=GMT in the request, so these ISO strings are UTC.
            "time_utc": datetime.fromisoformat(t),
            "grid_lat": resp.get("latitude"),
            "grid_lon": resp.get("longitude"),
            "elevation_m": resp.get("elevation"),
        }
        for api_name, col in HOURLY_VARIABLES.items():
            values = hourly.get(api_name)
            row[col] = values[i] if values else None
        # The API sends 0/1.
        if row["is_day"] is not None:
            row["is_day"] = bool(row["is_day"])
        rows.append(row)
    return rows


def build_table(paths: list[Path]) -> pa.Table:
    rows = []
    for p in paths:
        rows.extend(rows_from_raw(json.loads(p.read_text(encoding="utf-8"))))
    cols = {f.name: [r[f.name] for r in rows] for f in HOURLY_SCHEMA}
    table = pa.table(cols, schema=HOURLY_SCHEMA)
    return table.sort_by(
        [
            ("cell_lat", "ascending"),
            ("cell_lon", "ascending"),
            ("time_utc", "ascending"),
        ]
    )


def _atomic_write(table: pa.Table, dest: Path) -> None:
    """Write Parquet to a temp file then rename atomically."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, suffix=".parquet.tmp")
    os.close(fd)
    try:
        pq.write_table(table, tmp, compression="snappy")
        os.replace(tmp, dest)
    except Exception:
        os.unlink(tmp)
        raise


def rebuild() -> int:
    """Rebuild hourly.parquet from the whole raw archive. Returns the row count."""
    table = build_table(wx_archive.iter_raw())
    _atomic_write(table, wx_archive.HOURLY_PARQUET)
    return table.num_rows
