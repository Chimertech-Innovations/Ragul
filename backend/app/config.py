import os
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict
from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent.parent
for env_candidate in (BACKEND_DIR / ".env", Path.cwd() / ".env", BACKEND_DIR.parent / ".env"):
    if env_candidate.is_file():
        load_dotenv(env_candidate, override=False)

class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=[
            str(BACKEND_DIR / ".env"),
            str(Path.cwd() / ".env"),
        ],
        extra="ignore",
        env_file_encoding="utf-8"
    )

    APP_NAME: str = "RAGUL - Multilingual Voice-First Dairy AI Assistant"
    APP_VERSION: str = "2.0.0"
    DEBUG: bool = True
    
    # Server
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    
    # Database (Supabase PostgreSQL / Cloud)
    SUPABASE_URL: str = "https://gyuyfugxyauoiwfvmwjv.supabase.co"
    SUPABASE_KEY: str = ""
    TARGET_FARM_ID: str = "584cab92-d75d-4aa0-824a-c07423aa6453"
    DATABASE_URL: str = ""

    
    # LLM Settings (JarvisLabs / OpenAI / Groq / Ollama / vLLM)
    LLM_PROVIDER: str = "jarvislabs"
    JARVISLABS_API_KEY: str = ""
    OPENAI_API_KEY: str = ""
    LLM_API_BASE: str = "https://models.jarvislabs.net/v1"
    LLM_MODEL_NAME: str = "deepseek-v4.1-flash-1017"
    LLM_TEMPERATURE: float = 0.2
    
    # Audio & STT (Groq Cloud Whisper / faster-whisper)
    STT_PROVIDER: str = "groq"
    GROQ_API_KEY: str = ""
    GROQ_WHISPER_MODEL: str = "whisper-large-v3"
    WHISPER_MODEL_SIZE: str = "base"
    WHISPER_DEVICE: str = "cpu"
    WHISPER_COMPUTE_TYPE: str = "int8"
    
    # VAD Settings (Silero VAD)
    VAD_SAMPLE_RATE: int = 16000
    VAD_THRESHOLD: float = 0.65
    VAD_MIN_SPEECH_DURATION_MS: int = 280
    VAD_MIN_SILENCE_DURATION_MS: int = 3000
    VAD_ENERGY_THRESHOLD: float = 0.038
    
    # TTS Settings
    TTS_ENGINE: str = "browser_native"
    DEFAULT_LANGUAGE: str = "ta"

settings = Settings()
