"""python -m api  ->  serve the API and dashboard on 127.0.0.1 only (never all interfaces)."""

import os

import uvicorn

if __name__ == "__main__":
    port = int(os.getenv("API_PORT", "8000"))
    print(f"Dashboard: http://127.0.0.1:{port}/   API docs: http://127.0.0.1:{port}/docs")
    uvicorn.run("api.main:app", host="127.0.0.1", port=port, log_level="info")
