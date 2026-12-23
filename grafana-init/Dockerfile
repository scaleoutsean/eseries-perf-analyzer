FROM docker.io/library/python:3.15.3-alpine3.25

# Install Python dependencies
COPY requirements.txt /requirements.txt
RUN pip install --no-cache-dir -r /requirements.txt

# Copy dashboards directly into container
COPY dashboards /dashboards

# Copy the initialization script
COPY grafana_init.py /grafana_init.py

ENV GRAFANA_URL="https://grafana:3000"

# Make script executable and set as entrypoint
WORKDIR /
CMD ["python", "/grafana_init.py"]
