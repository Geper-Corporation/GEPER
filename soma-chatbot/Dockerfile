# SOMA's web interface for a hospital server. Build from the soma-chatbot folder:
#   docker build -t soma-web .
FROM python:3.11-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PYTHONDONTWRITEBYTECODE=1 SOMA_LOCAL_ONLY=1 SOMA_WEB_HOST=0.0.0.0
USER 10001
EXPOSE 8765
CMD ["python", "soma_web.py", "--no-browser"]
