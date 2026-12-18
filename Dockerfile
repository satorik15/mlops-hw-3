FROM python:3.11-slim
WORKDIR /srv
RUN apt-get update && apt-get install -y --no-install-recommends build-essential curl && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY nimbus ./nimbus
COPY conf ./conf
COPY prompts ./prompts
COPY tests ./tests
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/srv
CMD ["uvicorn", "nimbus.api:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]