FROM python:3.11-slim

WORKDIR /app

# Install uv for fast dependency resolution
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Copy project files
COPY pyproject.toml README.md LICENSE .python-version ./
COPY src/ ./src/
COPY main.py ./

# Install the package
RUN uv sync --locked

# Expose the port the app runs on
EXPOSE 3000

# Set default port for Alpic compatibility
ENV PORT=3000

# Command to run the application with Streamable HTTP transport
CMD ["uv", "run", "main.py"]
