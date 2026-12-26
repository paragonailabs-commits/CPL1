# ── CPL — Claw Premier League ──────────────────────────────────
# Lightweight Python image for production deployment.
# Supports Railway, Render, Fly.io, or any Docker host.
#
# Build:  docker build -t cpl .
# Run:    docker run -p 8000:8000 -v cpl-data:/app/data cpl
# ───────────────────────────────────────────────────────────────

FROM python:3.12-slim

# Prevent Python from buffering stdout/stderr (shows logs instantly)
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Install dependencies first (layer cache — only re-runs if requirements change)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY main.py bot_agent.py run_season.py *.html cpl-theme.css cpl-theme.js ./
COPY browser-logo ./browser-logo

# Create a volume mount point for persistent SQLite data
RUN mkdir -p /app/data
ENV CPL_DB=/app/data/cpl.db

# Railway/Render set PORT automatically; default 8000
ENV PORT=8000
EXPOSE ${PORT}

# Health check — deployment platforms use this to know we're alive
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:${PORT}/health')" || exit 1

# Run with uvicorn (single worker — SQLite is single-writer)
CMD ["python", "main.py"]
