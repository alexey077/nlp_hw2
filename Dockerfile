FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY news news
ENV NEWS_DATA=/data
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "news.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
