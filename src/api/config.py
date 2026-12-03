"""
Settings -- all environment-dependent values (DB URL, Redis URL, model paths)
are loaded here, from the .env file or environment variables. Pydantic
Settings (rather than raw os.environ) gives type validation, defaults and a
single documented place for configuration.
"""
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # +psycopg2 is explicit: in SQLAlchemy 2.1 a bare "postgresql://" now
    # picks the psycopg (v3) dialect by default even when psycopg2-binary is
    # installed (a real bug, reproduced and confirmed in a sandbox).
    database_url: str = "postgresql+psycopg2://invoice:invoice@localhost:5432/invoice"
    redis_url: str = "redis://localhost:6379/0"

    upload_dir: str = "data/uploads"
    sample_data_dir: str = "data/samples"

    # Inference backend: "pytorch_gpu" | "pytorch_cpu" | "onnx_int8" | "dummy"
    # "dummy" is only for testing/CI: it loads no real model and returns a
    # fixed fake result, so tests can run without a GPU or model checkpoint.
    inference_backend: str = "pytorch_gpu"
    lora_adapter_dir: str = "models/lora_combined_v1"
    onnx_int8_path: str = "models/onnx/model_int8.onnx"

    # Tesseract binary (the Python package "pytesseract" is only a wrapper;
    # the actual OCR engine is installed separately and must be on the system
    # PATH). On Windows the installer does not add it to PATH if that box is
    # unchecked, and already-open terminals do not see an updated PATH, so an
    # explicit override can be given here (env var TESSERACT_CMD).
    # None = auto-detect: check PATH first, then fall back to the standard
    # Windows install path (in src/api/inference.py).
    tesseract_cmd: str | None = None

    max_upload_mb: int = 10
    allowed_extensions: tuple = (".png", ".jpg", ".jpeg")


settings = Settings()
