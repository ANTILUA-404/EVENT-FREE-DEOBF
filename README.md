# FREE-DEOB (Local V3) — Discord Lua / Luau Deobfuscator Bot

Bot Discord multi-engine berbasis Python untuk analisis, dump, beautify, dekripsi, dan deobfuscation script **Lua / Luau** (Luraph, IronBrew1, MoonVeil, Voltfuscator, Fulcrum, Luwave/LuaQ, FlowAuth, FiveM `.luac`/`.fxap`, dan lainnya).

Didesain siap deploy ke **VPS Linux (`x86_64`)** hanya dengan mengisi `.env` lalu menjalankan `start.sh` atau `systemd`.

---

## Daftar Isi

1. [Fitur Utama](#fitur-utama)
2. [Daftar Command Discord](#daftar-command-discord)
3. [Arsitektur & Struktur Project](#arsitektur--struktur-project)
4. [Prasyarat & Spesifikasi VPS](#prasyarat--spesifikasi-vps)
5. [Quick Start Deploy di VPS Linux](#quick-start-deploy-di-vps-linux)
6. [Konfigurasi `.env` Lengkap](#konfigurasi-env-lengkap)
7. [Deploy 24/7 dengan `systemd`](#deploy-247-dengan-systemd)
8. [Catatan Penting & Keamanan](#catatan-penting--keamanan)

---

## Fitur Utama

- **Multi-Engine Deobfuscator Panel (`.deobf`):**
  - **Luraph** (`v14.3`, `v14.7`, `v14.8`, `v14.9`, `v15.0`, `v15.1`, `v15.2 BETA`, plus mode **Devirtualizer 15.2** & **Luraph-Logger V2 / `lphx.py`**)
  - **Fulcrum** (`fulcrum/fulcrum_cli.py`)
  - **Voltfuscator** (`voltdeob/voltdeob.py` — inner bytecode VM + layer-1 devirt + sandbox recovery)
  - **LuaQ / Luwave** (`luwave_luaq/runner.py` — mendukung mode `--live`)
  - **IronBrew1**, **FlowAuth** (`flowauth_deobfuscator/`), **LuauVMP** (`luauvmp/`), dan embedded `deobf/`
- **Local Logger V1 & V1.2 (`.l <file/url>`):**
  - Menjalankan engine `main.luau` (LOGGER V1) dan `main_v12.luau` (LOGGER 1.2) via `lune` & `lute` (`HOOKOP_BIN`)
  - Konfigurasi per-user interaktif via modal/tombol `.cfg`
- **Local MoonVeil Deobfuscator (`.mvdeobf`):**
  - Deteksi dan deobfuscation MoonVeil secara lokal tanpa API eksternal
- **FiveM & Luac Tools (`.fivem`):**
  - Decompile / Decrypt bytecode Lua 5.1–5.4 menggunakan `fivem_tools/luadec-5.2`, `luadec-5.3`, dan fallback `unluac.jar` (via Java JRE bawaan di `jre/bin/java`)
- **Local Luraph Dumper & LuaJIT Dumper (`.luraphdumper`, `.dump`):**
  - Dumper lokal tanpa cooldown (`.luraphdumper` via `luraph_dumper/` dan `.dump` via `luajit` sandbox dengan `RLIMIT_CPU`/`RLIMIT_FSIZE`)
- **Multi-Bot Supervisor:**
  - Mendukung 1 token (`DISCORD_TOKEN`) atau banyak bot sekaligus (`BOT_TOKENS` dipisah koma) dengan proses & event loop terisolasi per token
- **Auto-Setup Runtime Linux:**
  - Otomatis mengembalikan izin eksekusi (`chmod +x`) pada binary Linux bawaan dan otomatis fallback ke `jre/bin/java` di folder project

---

## Daftar Command Discord

### Command Umum

| Command | Deskripsi |
| :--- | :--- |
| `<prefix> <file/url>` | Proses source Lua/TXT dengan Logger V1 / V1.2 (prefix default: `.l`) |
| `.deobf <file/url>` | Buka panel Deobfuscator (Luraph, Fulcrum, Voltfuscator, LuaQ/Luwave, dll.) |
| `.luraphdeobf <file/url>` | Buka panel khusus versi Luraph (`v14.3` s/d `v15.2 BETA`, Devirtualizer, Logger V2) |
| `.ib1deobf <file/url>` | Deobfuscate script IronBrew1 |
| `.luraphdumper <file/url>` | Luraph Dumper lokal gratis (tanpa cooldown) |
| `.mvdeobf <file/url>` | Deteksi dan deobfuscate MoonVeil secara lokal |
| `.fivem <file/url>` | Decompile / Decrypt file FiveM / `.luac` / `.fxap` |
| `.detect <file/url>` | Deteksi jenis obfuscator secara lokal |
| `.beautify <file/url>` | Rapikan format kode Lua |
| `.rename <file/url>` | Rename variabel kode Lua |
| `.dump <file/url>` | Jalankan script di LuaJIT lokal dan tangkap output `table.concat` |
| `.goofy <file/url>` | Kirim file Lua/TXT ke Goofyscator API |
| `.cfg` | Buka panel pengaturan logger & prefix pribadi |
| `.get [url]` | Lihat config tersimpan atau download konten dari URL menjadi file |
| `.set [channel_id \| off]` | Batasi penggunaan bot hanya di channel tertentu pada server tersebut (Admin server) |
| `.shareinvite [off]` | Bagikan invite server ke owner bot (Admin server) |
| `.stats` | Tampilkan uptime, latency, CPU, RAM, OS, dan info build bot |
| `.help` | Tampilkan menu bantuan command |

### Command Khusus Owner (`OWNER_ID`)

| Command | Deskripsi |
| :--- | :--- |
| `.admin` | Tampilkan daftar command khusus owner |
| `.whitelist add/remove/list <user_id>` | Kelola user premium (bypass cooldown & limit upload lebih besar) |
| `.serverwhitelist [add/remove/list] [guild_id]` | Izinkan server dengan member di bawah `MIN_SERVER_MEMBERS` memakai bot |
| `.servers` | Kirim daftar seluruh server tempat bot berada ke DM owner |
| `.leave [confirm]` | Preview atau keluarkan bot dari server di bawah batas `MIN_SERVER_MEMBERS` |

---

## Arsitektur & Struktur Project

```text
EVENT-FREE-DEOBF/
├── bot.py                    # Entrypoint utama bot Discord, queue worker, multi-bot supervisor
├── bot_features.py           # Integrasi API & helper strip comments
├── local_features.py         # Detektor lokal, MoonVeil helper, LUAST runner
├── flowauth_integration.py   # Integrasi deteksi & fetch payload FlowAuth
├── lphx.py                   # Self-contained Luraph deobf engine (auto-unpack ke .lphxcache/)
├── luast_engine.py           # Engine LUAST recovery
├── luraph_dumper.py          # Wrapper Luraph dumper lokal
├── moonveil_detector.py      # Detektor signature MoonVeil
├── main.luau / main_v12.luau # Engine Logger V1 & V1.2
├── unluac.jar                # Bytecode Lua decompiler (dijalankan via jre/bin/java)
├── requirements.txt          # Dependency Python (discord.py, aiohttp, zstandard, psutil)
├── .env.example              # Template konfigurasi environment variables
├── start.sh                  # Script launcher otomatis untuk Linux VPS (.venv + chmod + runtime)
├── TutorialSetup.md          # Panduan lengkap deploy di VPS Linux bersih dari nol
├── deobf/                    # Modul deobfuscation internal & binary luau/luau-ast
├── fulcrum/                  # Fulcrum CLI & CFG recovery engine
├── voltdeob/                 # Voltfuscator deobfuscator & devirtualizer
├── luwave_luaq/              # LuaQ / Luwave runner
├── luauvmp/                  # Luau VMP / Luraph v14.7 recovery tools
├── luraph_dumper/            # Runtime & script dumper Luraph
├── fivem_tools/              # Binary luadec-5.2 & luadec-5.3 untuk Linux
├── flowauth_deobfuscator/    # Loader & deobfuscator FlowAuth
├── flowauth_runtime/         # Runtime Luau untuk FlowAuth
├── jre/                      # Java Runtime Environment (Linux x86_64) untuk unluac.jar
├── lute / lune / luajit / lua5.4 / luac5.4  # Binary runtime Linux x86_64
```

---

## Prasyarat & Spesifikasi VPS

> **Penting:** Binary bawaan (`lute`, `lune`, `luajit`, `lua5.4`, `jre`, `luadec`, `luau`) adalah binary **Linux `x86_64` (`amd64`)**. Gunakan VPS Linux `x86_64` (bukan ARM64).

- **OS:** Ubuntu `22.04 LTS` / `24.04 LTS` atau Debian `12` (`x86_64`)
- **Minimal (1 Bot):** 1–2 vCPU, **2 GB RAM + 2 GB Swap**, 15–20 GB SSD
- **Rekomendasi Lancar (Multi-Bot / Traffic Ramai):** 2–4 vCPU, **4 GB RAM + 2–4 GB Swap**, 25–40 GB NVMe SSD
- **Python:** `3.10+` (disertai `python3-venv` dan `python3-pip`)

---

## Quick Start Deploy di VPS Linux

> Untuk panduan pemula step-by-step dari VPS kosong (termasuk cara buat Swap, setup Discord Developer Portal, hingga `systemd`), baca lengkap di **[`TutorialSetup.md`](TutorialSetup.md)**.

### 1. Install Paket Dasar di VPS
```bash
sudo apt update && sudo apt install -y python3 python3-venv python3-pip git unzip libstdc++6 zlib1g
```

### 2. Clone Repository & Masuk ke Folder
```bash
git clone https://github.com/ANTILUA-404/EVENT-FREE-DEOBF.git /opt/free-deob
cd /opt/free-deob
```

### 3. Set `.env`
```bash
cp .env.example .env
nano .env
```
Minimal isi:
- `DISCORD_TOKEN` (atau `BOT_TOKENS` jika multi-bot)
- `OWNER_ID` (Discord User ID kamu)
- `MIN_SERVER_MEMBERS=0` jika ingin test di server pribadi dengan < 50 member

### 4. Jalankan Bot
```bash
chmod +x start.sh
bash start.sh
```
`start.sh` otomatis membuat `.venv`, menginstall `requirements.txt`, mengatur permission executable binary Linux, dan menjalankan `bot.py`.

---

## Konfigurasi `.env` Lengkap

| Variable | Default | Keterangan |
| :--- | :--- | :--- |
| `DISCORD_TOKEN` | *(wajib untuk 1 bot)* | Token bot Discord dari Developer Portal |
| `BOT_TOKENS` | *(opsional)* | Daftar token dipisah koma untuk menjalankan beberapa bot sekaligus |
| `OWNER_ID` | `1544295909863591957` | Discord User ID pemilik bot (akses `.admin`, `.whitelist`, dll.) |
| `PREFIX` | `.l` | Prefix utama pemrosesan logger |
| `CHANNEL_ID` | `0` | Kunci bot ke 1 channel ID global (`0` = bebas / atur per server via `.set`) |
| `MIN_SERVER_MEMBERS` | `50` | Minimal member server agar bot aktif (`0` = tanpa batas) |
| `SMALL_SERVER_MESSAGE` | auto | Pesan penolakan jika member server di bawah `MIN_SERVER_MEMBERS` |
| `TIMEOUT` | `800` | Timeout eksekusi job deobf (detik, maks `800`) |
| `MAX_DL` | `8388608` | Batas maksimal download file (byte, `8388608` = 8 MB) |
| `RELUA_TIMEOUT` | `240` | Timeout runner Luwave/LuaQ 2.7 (detik, `30`–`780`) |
| `RELUA_LIVE` | `1` | Jalankan Luwave/LuaQ dengan `--live` (`1` aktif, `0` nonaktif) |
| `VOLT_TIMEOUT` | `780` | Timeout Voltfuscator (detik, `60`–`800`) |
| `PASTEFY_TOKEN` | *(kosong)* | Token API Pastefy (opsional) |
| `SIXVMS_API_KEY` | *(kosong)* | API key 6vms (opsional) |
| `LUTE_BIN` | `lute` | Path binary `lute` |
| `LUNE_BIN` | `lune` | Path binary `lune` |
| `LUAJIT_BIN` | `luajit` | Path binary `luajit` |
| `JAVA_BIN` | `jre/bin/java` | Path Java untuk `unluac.jar` (otomatis fallback ke `jre/bin/java` atau `java` sistem) |
| `UNLUAC_JAR` | `unluac.jar` | Path file `unluac.jar` |
| `VERSION` | `1.0` | Versi yang ditampilkan di `.stats` |
| `SUPPORT_SERVER` | `https://dsc.gg/6vms` | Link tombol Support di `.stats` |
| `COMMANDS_URL` | `https://guns.lol/6vf0` | Link tombol View Commands di `.stats` |

---

## Deploy 24/7 dengan `systemd`

Buat service `/etc/systemd/system/free-deob.service`:

```ini
[Unit]
Description=FREE-DEOB Discord Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/free-deob
ExecStart=/bin/bash /opt/free-deob/start.sh
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```

Aktifkan dan jalankan:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now free-deob
sudo journalctl -u free-deob -f
```

---

## Catatan Penting & Keamanan

- **Jangan pernah commit `.env` ke repository publik!** File `.gitignore` sudah dikonfigurasi untuk mengecualikan `.env`, `.venv/`, `.local/`, `.lphxcache/`, `bot_tmp/`, serta file runtime `configs.json`, `servers.json`, dan `whitelist.json`.
- **Wajib aktifkan `Message Content Intent`** di Discord Developer Portal → **Bot** → **Privileged Gateway Intents** sebelum menjalankan bot.
- Jika menjalankan bot di Windows lokal, fitur yang bergantung pada binary Linux (`lute`, `lune`, `luajit`, `luadec`, `jre/bin/java`) disarankan dijalankan melalui **WSL2 (Ubuntu)** atau langsung di **VPS Linux**.
