# Tutorial Setup & Deploy Bot FREE-DEOB di VPS Linux (Dari Nol)

Panduan ini ditulis khusus untuk **VPS Linux yang masih bersih (fresh OS)** — belum ada Python, pip, atau konfigurasi apa pun — sampai bot berjalan 24/7 di background dan siap dipakai di Discord hanya dengan mengatur file `.env`.

> **Ringkasan cepat alur deploy:**
> 1. Siapkan VPS Linux (`Ubuntu 22.04` atau `24.04` **x86_64/amd64**) + aktifkan Swap
> 2. Buat Bot & ambil Token + User ID di Discord
> 3. Upload folder project ke VPS (`/opt/free-deob`)
> 4. Set `.env` dari `.env.example`
> 5. Jalankan `bash start.sh` untuk test, lalu pasang `systemd` agar jalan 24/7 otomatis

---

## Prasyarat VPS

- **OS yang disarankan:** Ubuntu `22.04 LTS` atau `24.04 LTS` (Debian 12 juga kompatibel).
- **Arsitektur CPU WAJIB `x86_64` (`amd64`):** Binary Linux bawaan di project ini (`lute`, `lune`, `luajit`, `lua5.4`, `jre`, `luadec`, `luau`) dikompilasi untuk `x86_64`. Jangan gunakan VPS ARM (`aarch64`).
- **Minimal Spek:**
  - **1 Bot:** 1–2 vCPU, 2 GB RAM (+ 2 GB Swap), 15–20 GB SSD.
  - **Multi-Bot (`BOT_TOKENS` 2–4 token) / Traffic Ramai:** 2–4 vCPU, 4 GB RAM (+ 2–4 GB Swap), 25–40 GB SSD.

---

## Langkah 1 — Login ke VPS & Siapkan Sistem

Login ke VPS lewat SSH dari terminal Windows (PowerShell / CMD / PuTTY):

```bash
ssh root@IP_VPS_KAMU
```

### 1.1 Cek Arsitektur CPU & OS
Pastikan output `uname -m` adalah `x86_64`:

```bash
uname -m
cat /etc/os-release
```

### 1.2 Update Paket & Install Tools Dasar
Install Python 3, `venv`, `pip`, `git`, `unzip`, `curl`, `nano`, dan library standar Linux:

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y python3 python3-venv python3-pip python3-dev build-essential \
  git curl wget unzip zip nano tmux ca-certificates libstdc++6 zlib1g
```

Pastikan Python minimal versi **3.10+** (Ubuntu 22.04 bawaan 3.10, Ubuntu 24.04 bawaan 3.12):

```bash
python3 --version
```

### 1.3 Buat Swap Memory (Sangat Penting agar Tidak Crash / OOM)
Deobfuscator VM Lua dan Java (`unluac.jar`) bisa memakan RAM besar saat memproses file berat. Tambahkan **Swap 2 GB** (atau 4 GB jika disk cukup):

```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
free -h
```

---

## Langkah 2 — Siapkan Bot & Token di Discord

### 2.1 Buat Bot & Aktifkan Intents
1. Buka **Discord Developer Portal**: https://discord.com/developers/applications
2. Klik **New Application** → beri nama bot → **Create**.
3. Masuk ke menu **Bot** di sebelah kiri:
   - Klik **Reset Token** → salin dan simpan tokennya (jangan dibagikan ke siapa pun!).
   - Scroll ke bagian **Privileged Gateway Intents** dan **WAJIB AKTIFKAN**:
     - ✅ **Message Content Intent** (Wajib, tanpa ini bot tidak bisa membaca command `.deobf`, `.help`, dll.)
     - *(Opsional)* ✅ **Server Members Intent** (membantu pembacaan jumlah member server lebih akurat).
   - Klik **Save Changes**.

### 2.2 Invite Bot ke Server Discord Kamu
1. Masuk ke menu **OAuth2** → **URL Generator**.
2. Pada **Scopes**, centang:
   - ✅ `bot`
3. Pada **Bot Permissions**, centang minimal:
   - ✅ `View Channels`
   - ✅ `Send Messages`
   - ✅ `Send Messages in Threads`
   - ✅ `Embed Links`
   - ✅ `Attach Files`
   - ✅ `Read Message History`
   - ✅ `Add Reactions`
   - *(Jika memakai fitur `.set` atau auto-leave server kecil, bisa tambah `Manage Messages` sesuai kebutuhan).*
4. Salin **Generated URL** di bagian bawah, buka di browser, lalu invite ke server Discord kamu.

### 2.3 Ambil Discord User ID Kamu (`OWNER_ID`)
1. Di aplikasi Discord kamu, buka **User Settings (⚙️)** → **Advanced** → aktifkan **Developer Mode**.
2. Klik kanan foto profil/username kamu → **Copy User ID**.
3. Simpan angka tersebut (contoh: `123456789012345678`).

---

## Langkah 3 — Upload Project ke VPS

Disarankan meletakkan project di `/opt/free-deob`.

### Opsi A — Upload langsung dari Windows pakai `scp` (Termudah)
Buka **PowerShell** di komputer Windows kamu (di luar folder atau di dalam `d:\wkoawkoakw`), lalu jalankan:

```powershell
# 1. Buat folder di VPS terlebih dahulu
ssh root@IP_VPS_KAMU "mkdir -p /opt/free-deob"

# 2. Upload seluruh isi folder FREE-DEOB (lebih cepat jika di-zip dulu!)
```

**Cara paling cepat & aman (Zip dulu di Windows agar permission & transfer tidak putus):**
1. Di Windows Explorer, masuk ke `D:\wkoawkoakw\FREE-DEOB`, pilih semua file (kecuali `.local`, `bot_tmp`, `__pycache__` jika ingin lebih ringan — tapi kalau mau langsung zip semua juga boleh), klik kanan → **Compress to ZIP file** → beri nama `free-deob.zip`.
2. Kirim ke VPS dari PowerShell Windows:
   ```powershell
   scp D:\wkoawkoakw\free-deob.zip root@IP_VPS_KAMU:/opt/free-deob/
   ```
3. Lalu di terminal SSH VPS:
   ```bash
   cd /opt/free-deob
   unzip free-deob.zip
   rm free-deob.zip
   ```
   *(Pastikan setelah di-unzip, file `bot.py`, `requirements.txt`, dan `.env.example` ada langsung di `/opt/free-deob/`, bukan di dalam subfolder ganda `/opt/free-deob/FREE-DEOB/`. Jika masuk subfolder, pindahkan dengan `mv FREE-DEOB/* FREE-DEOB/.* . 2>/dev/null || true`.)*

### Opsi B — Via WinSCP / FileZilla (GUI)
1. Connect ke VPS via protokol **SFTP** (`IP_VPS_KAMU`, port `22`, user `root`).
2. Buat folder `/opt/free-deob` di VPS, lalu drag & drop seluruh isi `D:\wkoawkoakw\FREE-DEOB` ke `/opt/free-deob`.

---

## Langkah 4 — Konfigurasi File `.env`

Masuk ke folder project di VPS:

```bash
cd /opt/free-deob
```

Salin template `.env.example` menjadi `.env`:

```bash
cp .env.example .env
```

*(Catatan: Jika kamu ikut meng-upload file `.env` lama dari Windows, kamu tetap disarankan menimpa atau mengecek ulang isinya agar token dan `OWNER_ID` memakai milikmu sendiri).*

Edit file `.env` menggunakan `nano`:

```bash
nano .env
```

### Penjelasan Lengkap Variabel di `.env`

| Variabel | Wajib? | Contoh / Default | Fungsi |
| :--- | :---: | :--- | :--- |
| `DISCORD_TOKEN` | **Ya** (untuk 1 bot) | `MTIzNDU2Nzg5...` | Token bot Discord kamu. |
| `BOT_TOKENS` | Opsional | `TOKEN1,TOKEN2` | Isi jika ingin menjalankan **banyak bot sekaligus** dalam 1 proses supervisor (dipisah koma). Jika kosong, bot otomatis pakai `DISCORD_TOKEN`. |
| `OWNER_ID` | **Ya** | `123456789012345678` | Discord User ID kamu. Memberi akses owner & bypass limit. |
| `MIN_SERVER_MEMBERS` | Opsional | `50` (atau `0`) | Minimal jumlah member agar server bisa memakai bot. **Set `0`** jika kamu ingin test di server pribadi yang membernya masih sedikit! |
| `CHANNEL_ID` | Opsional | `0` | Batasi bot hanya merespons di 1 channel tertentu (isi `0` untuk bebas / atur per server dengan `.set`). |
| `PREFIX` | Opsional | `.l` | Prefix tambahan (command utama `.help`, `.deobf`, `.fivem`, `.luraphdeobf`, dll. tetap aktif). |
| `TIMEOUT` | Opsional | `800` | Batas waktu proses deobfuscation (detik, maksimal `800`). |
| `MAX_DL` | Opsional | `8388608` | Batas maksimal ukuran download attachment/URL dalam byte (`8388608` = 8 MB). |
| `RELUA_TIMEOUT` | Opsional | `240` | Timeout untuk runner Luwave/LuaQ 2.7 (detik). |
| `RELUA_LIVE` | Opsional | `1` | Aktifkan mode `--live` pada runner LuaQ (`1` = aktif, `0` = mati). |
| `VOLT_TIMEOUT` | Opsional | `780` | Timeout untuk deobfuscator Voltfuscator (detik, `60`–`800`). |
| `PASTEFY_TOKEN` | Opsional | *(kosong)* | API token Pastefy (jika ingin upload output ke Pastefy). |
| `SIXVMS_API_KEY` | Opsional | *(kosong)* | API key layanan 6vms (jika memakai endpoint API eksternal 6vms). |
| `LUTE_BIN` | Otomatis | `lute` | Path binary `lute` (otomatis terdeteksi dari folder project). |
| `LUNE_BIN` | Otomatis | `lune` | Path binary `lune` (otomatis terdeteksi dari folder project). |
| `LUAJIT_BIN` | Otomatis | `luajit` | Path binary `luajit` (otomatis terdeteksi dari folder project). |
| `JAVA_BIN` | Otomatis | `jre/bin/java` | Path Java untuk `unluac.jar` (otomatis pakai `jre/bin/java` bawaan project atau `java` sistem). |
| `UNLUAC_JAR` | Otomatis | `unluac.jar` | Path file `unluac.jar`. |
| `VERSION` | Opsional | `1.0` | Label versi di command `.stats`. |
| `SUPPORT_SERVER` | Opsional | `https://dsc.gg/6vms` | Link support server di embed `.help`. |
| `COMMANDS_URL` | Opsional | `https://guns.lol/6vf0` | Link daftar command di embed `.help`. |

Simpan di `nano`: tekan **`Ctrl + O`**, lalu **`Enter`**, lalu **`Ctrl + X`**.

---

## Langkah 5 — Setup Python Environment & Test Jalankan Bot

Project ini sudah dilengkapi script `start.sh` yang otomatis:
- Membuat virtual environment `.venv` jika belum ada
- Menginstall semua package di `requirements.txt` (`discord.py`, `aiohttp`, `zstandard`, `psutil`)
- Mengaktifkan permission executable (`chmod +x`) untuk semua binary Linux bawaan (`lute`, `lune`, `luajit`, `lua5.4`, `luac5.4`, `jre/bin/*`, `fivem_tools/*`, `deobf/bin/*`, dll.)
- Menjalankan `bot.py`

Jalankan perintah berikut di `/opt/free-deob`:

```bash
cd /opt/free-deob
chmod +x start.sh
bash start.sh
```

Jika berhasil, proses install berjalan sebentar lalu di terminal tidak muncul error dan bot akan berstatus **Online** di server Discord kamu.

### Verifikasi di Discord
Coba ketik di channel Discord tempat bot berada:
- `.help` → harus memunculkan daftar command
- `.stats` → harus memunculkan statistik CPU, RAM, OS Linux VPS, uptime
- *(Jika di server test member < 50 dan lupa set `MIN_SERVER_MEMBERS=0` di `.env`, bot akan membalas pesan batas member. Set `MIN_SERVER_MEMBERS=0` di `.env` lalu restart bot).*

Jika sudah terverifikasi jalan normal, hentikan dulu test mode dengan menekan **`Ctrl + C`** di terminal VPS, lalu lanjut ke **Langkah 6** agar bot berjalan permanen 24/7.

---

## Langkah 6 — Deploy Permanen 24/7 dengan `systemd` (Recommended)

Dengan `systemd`, bot akan:
- Tetap berjalan meskipun kamu menutup SSH / mematikan PC
- **Auto-restart** otomatis jika sewaktu-waktu crash
- **Auto-start** otomatis jika VPS restart

### 6.1 Buat File Service `systemd`
Jalankan perintah ini di VPS:

```bash
sudo tee /etc/systemd/system/free-deob.service > /dev/null <<'EOF'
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
EOF
```

### 6.2 Aktifkan & Jalankan Service

```bash
sudo systemctl daemon-reload
sudo systemctl enable free-deob
sudo systemctl start free-deob
```

### 6.3 Perintah Operasional Sehari-hari

- **Cek status bot (apakah active/running):**
  ```bash
  sudo systemctl status free-deob
  ```
- **Lihat log bot secara real-time:**
  ```bash
  sudo journalctl -u free-deob -f
  ```
- **Restart bot (wajib setelah mengubah isi `.env`):**
  ```bash
  sudo systemctl restart free-deob
  ```
- **Stop bot:**
  ```bash
  sudo systemctl stop free-deob
  ```

---

## Alternatif: Menjalankan di Background dengan `tmux` (Jika Tidak Pakai `systemd`)

Jika kamu lebih suka melihat terminal interaktif sewaktu-waktu:

```bash
cd /opt/free-deob
tmux new -s deobbot
bash start.sh
```
- Keluar tanpa mematikan bot: tekan **`Ctrl + B`**, lepas, lalu tekan **`D`**.
- Masuk lagi ke terminal bot: `tmux attach -t deobbot`.

---

## Troubleshooting Error Umum

1. **`discord.errors.PrivilegedIntentsRequired`**
   - **Penyebab:** *Message Content Intent* belum dinyalakan.
   - **Solusi:** Buka Discord Developer Portal → menu **Bot** → nyalakan **Message Content Intent** → **Save Changes** → restart bot (`sudo systemctl restart free-deob`).

2. **`discord.errors.LoginFailure: Improper token has been passed`**
   - **Penyebab:** Token di `.env` salah, ada spasi ekstra, atau sudah expired/reset.
   - **Solusi:** Reset token di Developer Portal, update `DISCORD_TOKEN` (atau `BOT_TOKENS`) di `/opt/free-deob/.env`, lalu `sudo systemctl restart free-deob`.

3. **`Exec format error` saat menjalankan `lute`, `lune`, `luajit`, atau `java`**
   - **Penyebab:** VPS menggunakan arsitektur **ARM (`aarch64`)**, sedangkan binary bawaan berarsitektur **`x86_64`**.
   - **Solusi:** Gunakan VPS `x86_64` (`amd64`), atau ganti binary `lute`/`lune`/`luajit` dengan versi ARM64 dan install Java ARM (`sudo apt install -y default-jre-headless`) lalu set `JAVA_BIN=java` di `.env`.

4. **`Permission denied` pada binary**
   - **Solusi:** `start.sh` dan `bot.py` sudah otomatis melakukan `chmod +x`, tapi kamu bisa pastikan manual:
     ```bash
     cd /opt/free-deob
     chmod +x start.sh lute lune luajit luajit-legacy lua5.4 luac5.4 luraph_dumper/lune fivem_tools/* jre/bin/*
     ```

5. **Bot tiba-tiba berhenti / `Killed` saat proses file besar**
   - **Penyebab:** RAM VPS habis (OOM Killer).
   - **Solusi:** Cek `dmesg -T | grep -i oom`. Pastikan **Swap 2–4 GB** sudah aktif (Langkah 1.3), atau kurangi jumlah token di `BOT_TOKENS` menjadi 1 token saja jika RAM VPS ≤ 2 GB.

6. **Bot tidak membalas di server pribadi**
   - **Penyebab:** Default `MIN_SERVER_MEMBERS=50` atau `CHANNEL_ID` terkunci ke ID server lama.
   - **Solusi:** Set `MIN_SERVER_MEMBERS=0` dan `CHANNEL_ID=0` di `.env`, lalu restart bot.
