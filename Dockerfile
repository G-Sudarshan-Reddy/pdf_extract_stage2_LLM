FROM python:3.11-slim

# System deps for PyMuPDF
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        libgl1 \
        libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first (layer caching)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY phase4_extract.py .
COPY pdf_section_finder.py .
COPY output_from_riskdetails_examination_function.py .
COPY blob_io.py .
COPY queue_trigger.py .
COPY app.py .

# Copy prompts directory (required by extraction pipeline)
COPY prompts/ prompts/

# Non-root user for security
RUN useradd -m appuser && chown -R appuser:appuser /app
USER appuser

# Create output directory
RUN mkdir -p /app/output

# Health check — verify app is alive and not hung (reads timestamp from health file)
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import time; t=float(open('/tmp/phase4_health').read()); exit(0 if time.time()-t < 900 else 1)"

ENTRYPOINT ["python", "app.py"]
