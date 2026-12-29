FROM python:3.12-slim
WORKDIR /app
COPY forward.py .
CMD ["python", "-u", "forward.py"]
