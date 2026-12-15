import os
from pathlib import Path

from dotenv import load_dotenv


load_dotenv(Path(__file__).with_name(".env"))

DATABASE_URL = os.getenv("DATABASE_URL")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY") or os.getenv("openai")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-6.1-terra")
SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
DEV_USER_ID = os.getenv("BREAKTHINGS_DEV_USER_ID")
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY")
WEB_ORIGINS = os.getenv("WEB_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000").split(",")
