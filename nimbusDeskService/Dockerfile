FROM python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --timeout 120 --retries 5 -r requirements.txt

COPY nimbusDeskService/ ./nimbusDeskService/
COPY data/ ./data/
COPY scripts/ ./scripts/
COPY tools/ ./tools/

CMD ["python", "-m", "uvicorn", "nimbusDeskService.api.nimbusDeskApi:app", "--host", "0.0.0.0", "--port", "8000"]
