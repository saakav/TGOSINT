from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = PROJECT_ROOT / "config"
DATA_DIR = PROJECT_ROOT / "data"
POSTS_DIR = DATA_DIR / "posts"
RAW_DIR = DATA_DIR / "raw"
ANALYSIS_DIR = DATA_DIR / "analysis"
DIGESTS_DIR = DATA_DIR / "digests"
STATE_DIR = DATA_DIR / "state"
LOGS_DIR = PROJECT_ROOT / "logs"
