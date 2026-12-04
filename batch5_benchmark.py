"""Offline timing of fixed synthetic data; no map or model API calls."""
import contextlib
import io
import json
import runpy
import statistics
import time


def benchmark(n=11):
    with contextlib.redirect_stdout(io.StringIO()):
        runpy.run_path("batch4_fixed_experiment.py",run_name="__main__")
    timings=[]
    observations=[]
    for _ in range(n):
        capture=io.StringIO()
        started=time.perf_counter()
        with contextlib.redirect_stdout(capture):
            runpy.run_path("batch4_fixed_experiment.py",run_name="__main__")
        timings.append(round((time.perf_counter()-started)*1000,3))
        observations.append(json.loads(capture.getvalue()))
    assert all(observation==observations[0] for observation in observations)
    return {"n":n,"median_ms":statistics.median(timings),"min_ms":min(timings),
            "max_ms":max(timings),"samples_ms":timings,"fixture":observations[0]}


if __name__=="__main__":
    print(json.dumps(benchmark(),ensure_ascii=True))

