#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if [ ! -f ".env" ]; then
  echo "[ERROR] File .env belum ditemukan."
  echo "Salin dulu template: cp .env.example .env && nano .env"
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "[ERROR] python3 tidak ditemukan. Install dulu: sudo apt update && sudo apt install -y python3 python3-venv python3-pip"
  exit 1
fi

if [ ! -d ".venv" ]; then
  echo "[setup] Membuat virtualenv .venv..."
  python3 -m venv .venv
fi

# Pastikan dependency sudah terpasang di .venv
if ! .venv/bin/python -c "import discord, aiohttp, zstandard, psutil" >/dev/null 2>&1; then
  echo "[setup] Menginstall dependency dari requirements.txt..."
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -r requirements.txt
fi

# Pastikan permission executable aktif untuk binary Linux bawaan
chmod +x lute lune luajit luajit-legacy lua5.4 luac5.4 2>/dev/null || true
chmod +x luraph_dumper/lune fivem_tools/luadec-5.2 fivem_tools/luadec-5.3 2>/dev/null || true
chmod +x jre/bin/* flowauth_runtime/bin/* deobf/bin/* deobf/combined/legacy/bin/* deobf/compat/luraph_v15_1/bin/* 2>/dev/null || true

echo "[start] Menjalankan bot..."
exec .venv/bin/python -u bot.py
