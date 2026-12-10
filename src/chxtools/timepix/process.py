"""Helpful (workflowed) processing functions for timepix data."""
from pathlib import Path

import dask.dataframe as dd
import numpy as np
import tpx3awkward as tpx3
from scipy.sparse import coo_array as sparse
from tifffile import imwrite  # pyright: ignore[reportMissingImports]

from ..workflow import workflow
from .load import _guard_run_timepix, load_from_scan, proposal_path


@workflow
def convert_tpx3(
    run,
    config: tpx3.Tpx3Config | Path | str | None = None,
    processed_folder: str = "Compressed_Data",
    convert_parallel: bool = True
):
    """
    Top level postwise method to convert files for a run.

    Intended as run utility for when files did not automatically get converted. Conversion
    is local so make sure python is run on a file system holding the files and the host is powerful.
    (or you will have a very long tea break)

    Parameters
    ----------
    run:
        Tiled Bluesky run container containing the Timepix data stream.
    processed_folder: str, optional
        Subdirectory name to deposit processed Timepix parquet files.
    config: tpx3.Tpx3Config | Path | str | None = None
        config object or path for tpx3awkward's conversion parameters
    convert_parallel: bool = True
        flag for if tpx3awkward can convert files in parallel. Useful for edge sytems which are
        process or memory constrained.
    """
    timepixes = _guard_run_timepix(run)
    proposal = proposal_path(run)

    if isinstance(config, (Path, str)):
        config = Path(config)
        cfg_dict = config.read_text(encoding="utf-8")
        config = tpx3.Tpx3Config.model_validate_json(cfg_dict)

    for device, source in timepixes.items():
        target = proposal / processed_folder / device / str(run.start['scan_id'])
        files = run[source].read()
        if not isinstance(files, np.ndarray):  # pyright: ignore[reportAttributeAccessIssue]
            files = files.compute()
        files = [file.removeprefix("file:") for file in files.flat]

        k = list(filter(lambda x: Path(x).exists(), files))  # poss. future filter for when runs were cut/aborted
        print(Path.cwd())
        print(files)
        print(k)
        if convert_parallel:
            tpx3.convert_tpx3_files_parallel(files, output_dir=target, config=config)
        else:
            tpx3.convert_tpx3_files(files, output_dir=target, config=config)


def images_from_dataset(
    dataset: dd.DataFrame,
    dt: float,
    output_path: str | Path,
    prefix: str,
    sparsity: int = 0,
):
    """
    Transform timepix parquet files into images.

    Given a dataframe bins the events into images and can store them sparsely or as pure tiff.
    a negative dt is treated as wanting a single bin histogram (may be extended to how
    many frames for the set to be binned into), stable convention will be -1.

    Parameters
    ----------
    dataset: dd.DataFrame| pd.DataFrame
        the dataset to convert to images
    dt: float
        the time interval to chunk in. in units of secound, -1 for single histogram
    output_path: str | Path
        the folder to pipe values into
    prefix: str
        the name of the dataset in the saved files
    sparsity: int
        a metric for if tiff file or resectioned parquet files will be made
        (this is a future endeavor to load sparse from tiff)
    """
    if not ({"t", "xc", "yc"} <= set(dataset.columns)):
        raise ValueError("necesary columns ['t','xc','yc'] are not present")

    output_path = Path(output_path)
    dataset["xi"] = dataset["xc"].round().astype("int16")
    dataset["yi"] = dataset["yc"].round().astype("int16")

    if dt < 0:
        print("saving single histogram of full time domain")
        dense = dataset.groupby(["xi", "yi"]).size().rename("n").reset_index().compute()
        hist = sparse((dense.n, (dense.xi, dense.yi)), shape=(514, 514)).todense()
        imwrite(output_path / f"{prefix}_full.tiff", hist)
        return

    dt = dt * 1e9  # convert from secs to ns
    nsections = (dataset["t"].max() - dataset["t"].min()).compute() // dt
    print(f"sequence is roughly {nsections} long")
    # volume = nsections*512*512
    if nsections > 5000:
        if (
            nsections > 10000
            and not sparsity
            and input("this will make an image set > 20gb, proceed? (y/n)") not in ("y", "yes")
        ):
            return
        print("warning: this is a large dataset and may take some time. Consider using sparsity if not already")

    dataset["t_d"] = ((dataset.t - dataset["t"].min()) // dt).astype("uint32")
    count = dataset.groupby(["t_d", "yi", "xi"]).size().rename("n").reset_index()

    def save_to_file(df):
        if df.empty:
            return df
        print(df.name, end="\t")
        name = f"{prefix}_{df.name}"
        if sparsity > 0:
            df.to_parquet(output_path / f"{name}.parquet")
        else:
            im = sparse((df.n, (df.xi, df.yi)), shape=(514, 514)).todense()
            imwrite(output_path / f"{name}.tiff", im)
        return df.iloc[0:0]

    print("starting save ...", end="")
    if sparsity > 0:
        count.groupby(count.t_d // sparsity).apply(save_to_file).compute()
    else:
        count.groupby(["t_d"]).apply(save_to_file).compute()
    print("done")


@workflow()
def images_from_run(
    run,
    dt: float,
    prefix: str | None = None,
    processed_folder: str = "Compressed_Data",
    output_path: str | Path | None = None,
):
    """Generate TIFF or parquet image stacks for a Bluesky run's Timepix data.

    Parameters
    ----------
    run:
        Tiled Bluesky run container containing the Timepix data stream.
    dt: float
        Width of each time bin in seconds. A negative value generates a single
        full-duration histogram.
    prefix: str | None, optional
        Prefix used when writing output image files. If omitted, files are named
        using an automatic ``autorun_*`` sequence.
    processed_folder: str, optional
        Subdirectory name to search for processed Timepix parquet files.
    output_path: str | Path | None, optional
        Directory to write generated images into. defaults to the processed folder.
    """
    datastores = load_from_scan(run, processed_folder=processed_folder)

    for device, datasets in datastores.items():
        if output_path is None:
            path = proposal_path(run) / processed_folder / device / str(run.start["scan_id"]) / "images"
        else:
            path = Path(output_path)

        for i, dataset in enumerate(datasets):
            if not prefix:
                prefix = f"autorun_{i}"
            images_from_dataset(dataset, dt, output_path=path, prefix=prefix)
