#!/bin/bash
# Setup script for InvokeAI MCP Server

set -e

echo "=== InvokeAI MCP Server Setup ==="
echo

# Check if python3-venv is available
if ! python3 -m venv --help &> /dev/null; then
    echo "Error: python3-venv is not installed."
    echo "Please install it with: sudo apt install python3-venv"
    exit 1
fi

# Create virtual environment
echo "Creating virtual environment..."
python3 -m venv venv

# Activate virtual environment and install dependencies
echo "Installing dependencies..."
source venv/bin/activate
pip install --upgrade pip
pip install -e .

echo
echo "=== Setup Complete! ==="
echo
echo "To configure Claude Code, run:"
echo
printf 'claude mcp add --scope user invokeai "%s/venv/bin/mcp-server-invokeai"\n' "$PWD"
echo
echo "Then restart Claude Code to use the InvokeAI server."
