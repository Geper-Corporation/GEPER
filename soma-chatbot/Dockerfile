# SOMA's web interface for a hospital server. Build from the soma-chatbot folder:
#   docker build -t soma-web .
FROM python:3.11-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PYTHONDONTWRITEBYTECODE=1 SOMA_LOCAL_ONLY=1 SOMA_WEB_HOST=0.0.0.0
# The app folder belongs to root, so the folders SOMA writes to at run time (settings, comparison reports, the GitHub
# cache that hospital mode never fills, and data/ for the conversation memory database) are made here and given to the unprivileged user it runs as.
RUN mkdir -p /srv/.soma /srv/reports /srv/.soma_github_cache /srv/data && chown 10001 /srv/.soma /srv/reports /srv/.soma_github_cache /srv/data
USER 10001
EXPOSE 8765
CMD ["python", "soma_web.py", "--no-browser"]
