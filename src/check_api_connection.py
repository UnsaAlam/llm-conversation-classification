"""Manual connectivity check. Makes one real API call. Not a test, never collected by pytest."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from classification.classify import client, MODEL_NAME  # noqa: E402

response = client.models.generate_content(
    model=MODEL_NAME,
    contents="Reply with exactly: API connection successful.",
)
print(f"Model: {MODEL_NAME}")
print(response.text)