FROM python:3.13-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi==0.116.1 uvicorn==0.35.0 httpx==0.28.1
COPY payments /app/payments
CMD ["uvicorn", "payments.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
