"""Generate trusted machine-local native modules for this installation."""
from pathlib import Path
from time import perf_counter
from ._native import prepare

if __name__ == "__main__":
    t = perf_counter()
    prepare(Path(__file__).resolve().parent)
    print(f"Native preparation took {perf_counter()-t:.3f} s")
