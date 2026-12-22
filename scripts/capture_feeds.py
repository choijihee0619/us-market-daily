"""Record each poll separately. No .env keys are needed for these public feeds."""
from pathlib import Path
import sys

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.config import DATA_DIR, load_config
from src.collect.feeds import fetch_free, store_observation


def main():
    cfg = load_config()
    universe = pd.read_csv(DATA_DIR/"universe_sp500.csv")
    checks = []
    frame = fetch_free(cfg, universe, checks)
    store_observation(frame, checks, universe, "scheduled_poll")


if __name__ == "__main__":
    main()
