# Optional container for the API (used only by docker-compose.yml; nothing depends on it).
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY wildfire/ wildfire/
COPY api/ api/
COPY simulator/ simulator/
COPY db/ db/
# Inside the container the server must listen on all container interfaces;
# docker-compose publishes it on the host's 127.0.0.1 only.
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
