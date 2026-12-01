# Packaging for hosting only. Local development still uses the plain venv + runserver.
# Docker is used because the host must have the Tesseract OCR program installed, which a
# plain Python host cannot do.
FROM python:3.14-slim

# OMP_THREAD_LIMIT=1: Tesseract otherwise starts several threads that fight over the one small
# CPU a free host gives us, which makes OCR slower and uses more memory.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OMP_THREAD_LIMIT=1

# tesseract-ocr = the OCR program; curl is only used below to fetch the language files.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# English + Hindi language files (the repo does not store them; see settings.TESSDATA_DIR).
RUN mkdir -p tessdata \
    && curl -fsSL -o tessdata/eng.traineddata https://github.com/tesseract-ocr/tessdata_fast/raw/main/eng.traineddata \
    && curl -fsSL -o tessdata/hin.traineddata https://github.com/tesseract-ocr/tessdata_fast/raw/main/hin.traineddata

COPY . .

# Gather css/js/fonts into staticfiles/ for WhiteNoise. The key is a throwaway used only for this step.
RUN SECRET_KEY=build-only-key DEBUG=0 python manage.py collectstatic --noinput

# Create/upgrade the database tables (this also seeds the rules), then start the web server.
# One worker (a free host has 512 MB of memory) with two threads; the long timeout is for
# OCR on several photos in one request.
CMD ["sh", "-c", "python manage.py migrate --noinput && exec gunicorn maapdand.wsgi --bind 0.0.0.0:${PORT:-8000} --workers 1 --threads 2 --timeout 300"]
