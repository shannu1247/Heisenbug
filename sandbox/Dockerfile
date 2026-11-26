# Heisenbug sandbox: the sealed box where every test experiment runs.
FROM python:3.12-slim

# Test tools inside the box. Pinned so every experiment uses the same versions.
RUN pip install --no-cache-dir \
        pytest==9.2.0 \
        pytest-xdist==3.8.0 \
        time-machine==3.6.0

# Our plugin (applies perturbations) and driver (runs the repetitions).
COPY hb_plugin.py hb_driver.py /opt/hb/
ENV PYTHONPATH=/opt/hb

# Run as a normal user, never as root.
RUN useradd --create-home --uid 10001 runner
USER runner
WORKDIR /work

# Python should not write .pyc files into the copied repo, and should print output at once.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

CMD ["python", "/opt/hb/hb_driver.py"]
