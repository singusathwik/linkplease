import os
from dotenv import load_dotenv

load_dotenv()

class Settings:
    PSEUDOGRAM_API_URL: str = os.getenv("PSEUDOGRAM_API_URL", "https://pseudogram-api.onrender.com").rstrip("/")
    API_KEY: str = os.getenv("PSEUDOGRAM_API_KEY", os.getenv("API_KEY", ""))
    DATABASE_PATH: str = os.getenv("DATABASE_PATH", "linkplease.db")
    
    # Rate limit: 10 requests per rolling 60 seconds for POST /v1/dm/send
    RATE_LIMIT_CALLS: int = int(os.getenv("RATE_LIMIT_CALLS", "10"))
    RATE_LIMIT_PERIOD: float = float(os.getenv("RATE_LIMIT_PERIOD", "60.0"))
    
    # Retries & Backoff
    MAX_RETRIES: int = int(os.getenv("MAX_RETRIES", "8"))
    INITIAL_BACKOFF_SECONDS: float = float(os.getenv("INITIAL_BACKOFF_SECONDS", "1.5"))
    BACKOFF_MULTIPLIER: float = float(os.getenv("BACKOFF_MULTIPLIER", "2.0"))
    
    # Reconciliation Polling
    RECONCILE_INTERVAL_SECONDS: float = float(os.getenv("RECONCILE_INTERVAL_SECONDS", "3.0"))
    MAX_POLL_ATTEMPTS: int = int(os.getenv("MAX_POLL_ATTEMPTS", "30"))
    
    # Webhook signature verification (Part B)
    VERIFY_SIGNATURE: bool = os.getenv("VERIFY_SIGNATURE", "true").lower() in ("true", "1", "yes")

settings = Settings()
