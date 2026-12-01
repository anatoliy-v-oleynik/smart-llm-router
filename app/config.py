import os
from dotenv import load_dotenv

load_dotenv()

DB_PATH = os.getenv("DB_PATH", "/data/router.db")
ROUTER_API_KEY = os.getenv("ROUTER_API_KEY", "sk-local-smart-router")

DEFAULT_TIMEOUT_SEC = float(os.getenv("DEFAULT_TIMEOUT_SEC", "25.0"))
FIRST_TOKEN_TIMEOUT_SEC = float(os.getenv("FIRST_TOKEN_TIMEOUT_SEC", "12.0"))
PENALTY_ON_ERROR = float(os.getenv("PENALTY_ON_ERROR", "35.0"))
PENALTY_ON_SLOW = float(os.getenv("PENALTY_ON_SLOW", "15.0"))
PENALTY_DECAY_STEP = float(os.getenv("PENALTY_DECAY_STEP", "10.0"))
PENALTY_DECAY_INTERVAL_SEC = int(os.getenv("PENALTY_DECAY_INTERVAL_SEC", "300"))

IQ_WEIGHT = float(os.getenv("IQ_WEIGHT", "5.0"))
TTFT_PENALTY_DIVISOR = float(os.getenv("TTFT_PENALTY_DIVISOR", "100.0"))
MAX_FALLBACK_SECONDS = float(os.getenv("MAX_FALLBACK_SECONDS", "40.0"))
PROVIDER_COOLDOWN_SEC = int(os.getenv("PROVIDER_COOLDOWN_SEC", "60"))
LOG_KEEP_COUNT = int(os.getenv("LOG_KEEP_COUNT", "200"))

DEBUG_LOG_PATH = os.getenv("DEBUG_LOG_PATH", "/data/router_debug.log")