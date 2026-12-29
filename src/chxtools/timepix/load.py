"""Helpful loader functions for timepix data."""

from pathlib import Path

import dask.dataframe as dd
import numpy as np

_proposal_root_dir: Path = Path("/nsls2/data/chx/proposals")
_processed_folder: str = "Compressed_Data"


def proposal_path(run) -> Path:
    """Auto gen source path for each run."""
    start = run.start
    cycle = start["cycle"]
    proposal = start["proposal"]["proposal_id"]

    return _proposal_root_dir / cycle / f"pass-{proposal!s}"


def _guard_run_timepix(run) -> dict[str, str]:
    """Reusable guard clause to check if timepix devices are in run and return names and file channels of devices."""
    if "primary" not in run:
        raise ValueError("primary data stream not present")

    start = run.start
    data = run["primary/data"]

    kws = ['tpx', 'timepix']
    dets = [det for det in start["detectors"] if any(kw in det for kw in kws)]

    if not any(dets):
        raise ValueError("the timepix detector was not listed in this run")

    refs = {}
    for channel_name in data:
        dev = [det for det in dets if det in channel_name]
        if any(dev) and 'file' in channel_name:
            refs[dev[0]] = "primary/data/" + channel_name

    return refs


def load_from_scan(run, processed_folder=_processed_folder) -> dict[str, list[dd.DataFrame]]:
    """
    Fuzzy search to find the processed parquet files with the current tiled run container.

    Parameters
    ----------
    run:
        Tiled Bluesky Run Container
    processed_folder:
        alternate folder name for processed data
    """
    timepixes = _guard_run_timepix(run)
    proposal = proposal_path(run)

    datasets = {}

    for device, source in timepixes.items():
        narrow: str = ""
        candidates = (
            f"{processed_folder}/{device}/{run.start['scan_id']}",
            f"{processed_folder}/{device}",
            processed_folder,
            f"assets/{device}", "assets", "")

        for candidate in candidates:
            narrow = candidate
            if (proposal / narrow).exists(): break  # ruff: ignore[multiple-statements-on-one-line-colon]

        dataset = run[source].read()
        if not isinstance(dataset, np.ndarray):  # pyright: ignore[reportAttributeAccessIssue]
            dataset = dataset.compute()

        datasets[device] = [
            dd.read_parquet(find_from_source(fileset[0], proposal, narrow)) for fileset in dataset
        ]
    return datasets


def find_from_source(source: Path | str, base: Path | None = None, processed_folder: str = _processed_folder):
    """
    Given the source file and a lowest directory to search in, looks for the associated processed files.

    Parameters
    ----------
    source: Path | str
        The exact path of a source file ie one of the timepix files from the run.
    base: Path | None = None
        The base path of where you want to look. Typically this is the proposal directory but older data may exist
        outside that.
    processed_folder: str = "Compressed_Data"
        A best guess name of which folder in the base dir the data is in.
    """
    if isinstance(source,str):
        source = Path(source.removeprefix("file:"))

    hash = source.stem.split("-")[0]
    if not base:
        chain = source.parts
        base_ind = chain.index("assets")
        base = Path(*chain[:base_ind])
    narrow = base / processed_folder
    schema = f"{hash}*_cent.parquet"

    flist = list(narrow.rglob(schema))  # first guess
    if not any(flist):
        flist = list(base.rglob(schema))
        if not any(flist):
            raise FileNotFoundError("files not found in even base directory, perhaps files are routed elsewhere")
        print(f"found files of prototype {base / schema}")
    else:
        print(f"found files of prototype {narrow / schema}")

    return flist
