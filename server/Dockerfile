FROM python:3.13-slim
WORKDIR /app
COPY src ./src
COPY server ./server
RUN useradd --system --uid 10001 app && mkdir /data && chown app /data
USER app
ENV WHENBREAKS_DB=/data/whenbreaks.db PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8080
CMD ["python", "server/whenbreaks_server.py", "serve", "--host", "0.0.0.0"]
