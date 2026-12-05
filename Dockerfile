FROM python:3.15-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py checkmk.py ./
COPY static/ static/

# The app writes nothing to disk and port 9000 needs no privileges.
USER nobody

EXPOSE 9000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "9000"]
