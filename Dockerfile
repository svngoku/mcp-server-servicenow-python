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

# Bind all interfaces so the published port is reachable from outside the container.
# main.py defaults to loopback because the MCP endpoint is unauthenticated; this is
# the deliberate opt-in. Restrict access at the network boundary, and set
# MCP_ALLOWED_HOSTS / MCP_ALLOWED_ORIGINS to enable Host/Origin validation.
ENV HOST=0.0.0.0

# Command to run the application with Streamable HTTP transport
CMD ["uv", "run", "main.py"]
