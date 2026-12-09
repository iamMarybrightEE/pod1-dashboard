"""python -m api  ->  serve the Pod 1 API (and the built dashboard) on http://127.0.0.1:8000

HOST and PORT can be set in the environment (the Docker image uses 0.0.0.0:7860)."""
import os

import uvicorn

if __name__ == "__main__":
    uvicorn.run("api.app:app", host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8000")))
