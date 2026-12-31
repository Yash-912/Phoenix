FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py db.py schemas.py incident_trace.py intake.py redact.py .
COPY dashboard ./dashboard

RUN useradd --create-home --shell /bin/false phoenix
USER phoenix

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
