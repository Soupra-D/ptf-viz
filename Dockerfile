FROM python:3.11-slim

WORKDIR /app

# Copy project files
COPY . /app/

# Expose port
EXPOSE 8000

# Set environment variables if needed
ENV PYTHONUNBUFFERED=1

# Run the app
CMD ["python3", "app.py", "--host", "0.0.0.0", "--port", "8000"]
