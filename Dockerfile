FROM python:3.12-slim
WORKDIR /app
COPY server.py /app/server.py
COPY public /app/public
ENV PORT=8000
EXPOSE 8000
CMD ["python3", "/app/server.py"]
