import yaml


def load_watchlist(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))["stocks"]

