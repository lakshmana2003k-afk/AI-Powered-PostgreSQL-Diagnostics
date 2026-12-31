import os

# Point tests at addresses where nothing listens, so they never touch a real DB or LLM.
os.environ["DATABASE_URL"] = "postgresql://nobody@127.0.0.1:1/none"
os.environ["LMSTUDIO_BASE_URL"] = "http://127.0.0.1:1/v1"
os.environ["ADMIN_API_KEY"] = "test-only"
