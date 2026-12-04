FROM python:3.12-slim

# Don't buffer logs; don't write .pyc files into the image.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
# --chmod makes the image work no matter what permissions the files have on the host.
COPY --chmod=0644 requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chmod=0644 orders_generator.py .

# Run as a non-root user.
RUN useradd --create-home --uid 10001 app
USER app

CMD ["python", "orders_generator.py"]
