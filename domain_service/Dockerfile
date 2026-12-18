FROM python:3.11-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py .
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/srv
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8001"]