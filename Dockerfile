FROM python:3.11-slim

WORKDIR /app

# Copy package files
COPY pyproject.toml MANIFEST.in README.md LICENSE ./
COPY invokeai_mcp_server.py ./
COPY mcp_server_invokeai/ ./mcp_server_invokeai/
COPY server.json SKILL.md lhm.plugin.json ./
COPY assets/ ./assets/

# Install the package
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir .

# Run the MCP server
CMD ["mcp-server-invokeai"]
