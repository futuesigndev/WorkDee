# 🚀 Deployment Guide — FutureSign Corporate Web Template

> เอกสารนี้ครอบคลุมการ Deploy ระบบในทุก environment รวมถึงแนวทางการต่อยอด Business Logic
> สำหรับทีมที่นำ Template นี้ไป clone และพัฒนาต่อ

---

## สารบัญ

1. [System Architecture](#1-system-architecture)
2. [Prerequisites](#2-prerequisites)
3. [Environment Variables — สิ่งที่ต้องกำหนดก่อน Deploy](#3-environment-variables)
4. [สิ่งที่ไม่ควรขึ้น Git (Security Checklist)](#4-security-checklist--ไม่ควรขึ้น-git)
5. [Local Development Setup](#5-local-development-setup)
6. [Docker Deployment](#6-docker-deployment)
7. [การเปลี่ยน Port ใน Docker](#7-การเปลี่ยน-port-ใน-docker)
8. [Production Checklist](#8-production-checklist)
9. [Business Logic — สิ่งที่แต่ละ Webapp ต้องทำเอง](#9-business-logic--สิ่งที่แต่ละ-webapp-ต้องทำเอง)
10. [LINE OA Integration](#10-line-oa-integration)
11. [Photo Storage — ที่เก็บรูปเช็คอิน (งาน 020)](#11-photo-storage--ที่เก็บรูปเช็คอิน-งาน-020)
12. [รายการลงเวลา และการตรวจสอบยอมรับ/ไม่ยอมรับ (งาน 022)](#12-รายการลงเวลา-และการตรวจสอบยอมรับไม่ยอมรับ-งาน-022)
13. [Session และการตัดสิทธิ์ทันที (งาน 023)](#13-session-และการตัดสิทธิ์ทันที-งาน-023)
14. [Runtime facts — สิ่งที่ต้องรู้ก่อน deploy (งาน 033)](#14-runtime-facts--สิ่งที่ต้องรู้ก่อน-deploy-งาน-033)

---

## 1. System Architecture

```
┌─────────────────────────────────────────────────────────┐
│                    Browser / LINE App                   │
└───────────────────┬─────────────────────────────────────┘
                    │ HTTPS
         ┌──────────▼──────────┐
         │   Next.js Frontend  │  Port 3019
         │   (Standalone SSR)  │
         └──────────┬──────────┘
                    │ Internal API proxy /api/*
         ┌──────────▼──────────┐
         │  FastAPI Backend    │  Port 8019
         │  (Python / uvicorn) │
         └──────┬──────┬───────┘
                │      │
     ┌──────────▼┐  ┌──▼──────────┐
     │ PostgreSQL │  │    Redis    │
     │  Port 5432 │  │  Port 6379  │
     └────────────┘  └─────────────┘
```

**Internal Communication (Docker):**
- Frontend → Backend ผ่าน `/api/*` rewrite ของ Next server (ไม่ได้เรียกจากเบราว์เซอร์) — **ปลายทางคือค่า
  `NEXT_PUBLIC_API_URL` ที่ฝังตอน build** และโค้ดส่วนนี้รันอยู่ *ใน container ของ frontend* ค่าที่ถูกต้องจึงเป็น
  ชื่อ service ของ compose + port ที่ backend ฟังอยู่ภายใน container: งาน 041 เปลี่ยนค่า default ใน
  `docker-compose.yml` เป็น **`http://backend:8000`** (เดิม `http://localhost:8019` ซึ่งใช้ได้เฉพาะตอนรัน
  ทั้งสองโปรเซสบนเครื่องเดียวกัน — ใน container มันจะชี้กลับมาที่ frontend เอง หน้าเว็บเลยได้ 500 จาก rewrite)
  ถ้า backend อยู่คนละ host ใน production ให้ override ด้วย `NEXT_PUBLIC_API_URL=https://api.…` (ดู §3.2, §7.3)
- Backend → PostgreSQL ผ่าน `db:5432` (docker network)
- Backend → Redis ผ่าน `redis:6379` (docker network)

---

## 2. Prerequisites

| Tool | Version | หมายเหตุ |
|------|---------|---------|
| Docker | 24.x+ | รวม Docker Compose v2 |
| Python | 3.12+ | เฉพาะ Local Dev |
| Node.js | 20 LTS | เฉพาะ Local Dev |
| PostgreSQL | 15+ | หรือใช้ Docker |
| Redis | 7+ | หรือใช้ Docker |

---

## 3. Environment Variables

### 3.1 Backend — `backend/.env`

คัดลอกจาก template แล้วแก้ไขค่า:
```bash
cp backend/.env.example backend/.env
```

| Variable | จำเป็น | คำอธิบาย |
|----------|--------|---------|
| `DATABASE_URL` | ✅ | Connection string PostgreSQL |
| `REDIS_URL` | ✅ | Connection string Redis |
| `CORE_API_URL` | ✅ | URL ของ FutureSign Core-API |
| `CORE_API_KEY` | ✅ | API Key จาก Core-API |
| `SECRET_KEY` | ✅ | JWT signing key — **ต้อง generate ใหม่ทุก webapp** |
| `APP_NAME` | ⬜ | ชื่อแอปที่ FastAPI ใช้ (`title` ของ API และคำตอบ `/health`) — default `WorkDee`; **ชื่อที่ผู้ใช้เห็นบนหน้าเว็บมาจาก `app_settings.app_name`** (แก้ที่ Admin UI → Settings) ไม่ใช่ค่านี้ |
| `ALGORITHM` | ⬜ | อัลกอริทึมที่ใช้ถอด/ตรวจ JWT — default `HS256` (WorkDee ไม่มีกุญแจของ Core-API จึงใช้ค่านี้กับ token ที่ตัวเองออกเท่านั้น) |
| `CORS_ORIGINS` | ✅ | URL ของ Frontend คั่นด้วย `,` (ค่า default ในโค้ด: `http://localhost:3019,http://127.0.0.1:3019`) |
| `COOKIE_SECURE` | ✅ | `False` = dev (HTTP), `True` = prod (HTTPS) |
| `COOKIE_SAMESITE` | ✅ | `lax` = dev, `none` = cross-site prod |
| `REFRESH_TOKEN_EXPIRE_SECONDS` | ⬜ | อายุ cookie ของ refresh token — default `604800` (7 วัน) |
| `ACCESS_TOKEN_EXPIRE_SECONDS` | ⬜ | default `900` — **ไม่มีโค้ดของแอปอ่านค่านี้แล้ว** (ตรวจซ้ำในงาน 041): WorkDee ไม่ได้เป็นคนกำหนดอายุ access token (Core-API เป็นคนออกและกำหนด) ตัวเลขนี้จึงเป็นค่าอ้างอิงที่ตกค้าง — ที่ยังลบไม่ได้เพราะชุดทดสอบใน `.scratch/` ใช้เป็นอายุของ token ปลอม (ดู §13) |
| `SESSION_MAX_RENEWALS` | ⬜ | จำนวนครั้งสูงสุดที่ session หนึ่งต่ออายุอัตโนมัติได้ — default `3` (ดู §13) |
| `SESSION_MAX_AGE_MINUTES` | ⬜ | เวลารวมสูงสุดของการ login 1 ครั้ง (นาที) — default `60` (ดู §13) |
| `APP_ENV` | ⬜ | ชื่อ environment — `development` (default) หรือ `production` เมื่อ deploy (ปัจจุบันเป็นข้อมูลประกอบเท่านั้น ไม่มีโค้ดส่วนไหนอ้างอิง) |
| `LINE_CHANNEL_ACCESS_TOKEN` | ⬜ | Optional — ตั้งผ่าน Admin UI แทนได้ |
| `LINE_CHANNEL_SECRET` | ⬜ | Optional — ตั้งผ่าน Admin UI แทนได้ |
| `LINE_LIFF_ID` | ⬜ | Optional — ตั้งผ่าน Admin UI แทนได้ |
| `LINE_API_BASE` | ⬜ | host ของ LINE Messaging API — default `https://api.line.me` (มีไว้ให้ test/stub ชี้ไปที่อื่น ปลายทางใน production ไม่ต้องแก้) |
| `LINE_DATA_API_BASE` | ⬜ | host ของ LINE data API ที่ใช้อัปโหลดรูป rich menu — default `https://api-data.line.me` (เหตุผลเดียวกับ `LINE_API_BASE`) |
| `ENABLE_API_DOCS` | ⬜ | เปิด `/docs`, `/redoc`, `/openapi.json` — **default `false`** (ปิด) ควรเปิดเฉพาะตอนพัฒนา |
| `SQL_ECHO` | ⬜ | พิมพ์ทุกคำสั่ง SQL ลง log — **default `false`** (ปิด) |
| `PHOTO_STORAGE_DIR` | ⬜ | โฟลเดอร์เก็บรูปเช็คอิน — default `storage/checkin_photos` (อยู่ในโฟลเดอร์ backend) ดูหัวข้อ 11 |
| `PHOTO_MAX_BYTES` | ⬜ | ขนาดรูปสูงสุด (ไบต์) — default 5 MB (`5242880`) |

> ทั้ง 4 ตัวเป็นค่าฝั่ง infrastructure ไม่มีหน้าเว็บให้แก้ — บน production ค่าที่ไม่ถูกต้องจะถูกปรับเป็นค่า default พร้อม log เตือน 1 บรรทัด (ไม่ทำให้แอปเริ่มไม่ได้)

> [!NOTE]
> **WorkDee ไม่ได้ต่อ Oracle โดยตรงและไม่ต้องตั้งค่า `ORACLE_*` ใด ๆ** — ข้อมูลพนักงานทั้งหมด (รวมแผนก/ฝ่าย)
> มาจาก FutureSign Core-API ผ่าน `CORE_API_URL` + `CORE_API_KEY` เท่านั้น ถ้ามีคีย์ `ORACLE_*` ค้างอยู่ใน
> `backend/.env` (เช่นยกมาจาก template หรือเครื่องอื่น) มันจะถูก **เพิกเฉย** — `config.py` ตั้ง
> `extra="ignore"` ไว้ คีย์ที่ไม่รู้จักจึงไม่ทำให้แอปเริ่มไม่ได้ และไม่มีโค้ดส่วนไหนอ่านคีย์เหล่านั้น

**สร้าง SECRET_KEY ใหม่:**
```bash
# Linux/macOS/WSL
openssl rand -base64 32

# Python
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

### 3.2 Frontend — `frontend/.env.local`

คัดลอกจาก template แล้วแก้ไขค่า:
```bash
cp frontend/.env.local.example frontend/.env.local
```

| Variable | จำเป็น | คำอธิบาย |
|----------|--------|---------|
| `NEXT_PUBLIC_API_URL` | ✅ | URL ที่ **container ของ frontend** ใช้ต่อกับ backend (ไม่ใช่ค่าที่เบราว์เซอร์เรียก — หน้าเว็บเรียก origin ตัวเองแล้วให้ Next proxy) — เป็นปลายทางของ `/api/*` rewrite และของ fetch ฝั่ง server: ค่า fallback ในโค้ดคือ `http://localhost:8019` (dev บนเครื่องเดียว) ส่วน build arg ของ compose มีค่า default เป็น `http://backend:8000` (ชื่อ service + port ใน container) |
| `NEXT_PUBLIC_APP_NAME` | ⬜ | ชื่อ App ที่แสดงบน browser tab (ค่าเริ่มต้นก่อนที่ชื่อจาก `app_settings.app_name` จะโหลดเสร็จ) |
| `NEXT_PUBLIC_LIFF_API_URL` | ⬜ | URL สาธารณะของ frontend สำหรับทดสอบ LIFF/Webhook ผ่าน tunnel เฉพาะ dev (ใช้สร้าง `allowedDevOrigins` ของ `next dev` — ไม่มีผลกับ production build) |
| `NEXT_PUBLIC_LIFF_ID` | ⬜ | LIFF ID สำรองของหน้า “QR Code” ใน dashboard/line (ค่าจริงอ่านจาก Admin UI → Settings) ใช้เฉพาะเมื่อยังไม่ได้ตั้งค่าใน DB |

> [!IMPORTANT]
> ค่าที่ขึ้นต้นด้วย `NEXT_PUBLIC_` **ถูกฝังตอน build** ไม่ได้อ่านตอนรัน: ใน Docker ต้องส่งเป็น build arg
> (`NEXT_PUBLIC_API_URL` ตั้งไว้แล้วใน `docker-compose.yml` → §6.1) การแก้ `.env.local` บนเครื่องที่รันอยู่
> ไม่มีผลกับ bundle ที่ build ไปแล้ว — ต้อง build ใหม่เสมอ

---

## 4. Security Checklist — ไม่ควรขึ้น Git

> [!CAUTION]
> ไฟล์เหล่านี้ถูก `.gitignore` ครอบคลุมแล้ว แต่ **ต้องตรวจสอบอีกครั้งก่อน `git add`** เสมอ

### ❌ ไฟล์ที่ต้องไม่อยู่บน Git

| ไฟล์ | เหตุผล |
|------|--------|
| `backend/.env` | Database URL, API Keys, JWT Secret Key |
| `frontend/.env.local` | API URLs ที่ specific กับ environment |
| `**/.env.*.local` | Environment-specific secrets ทุกชนิด |
| `*.pem`, `*.key`, `*.crt` | SSL Certificates และ Private Keys |
| `**/__pycache__/` | Python compiled cache |
| `**/.venv/` | Virtual environment |
| `**/node_modules/` | Node.js dependencies |
| `**/.next/` | Next.js build output |
| `backend/node_modules/` | Dev leftover จาก backend |

### ✅ ไฟล์ที่ควรขึ้น Git (ปลอดภัย)

| ไฟล์ | เหตุผล |
|------|--------|
| `backend/.env.example` | Template — ไม่มีค่าจริง |
| `frontend/.env.local.example` | Template — ไม่มีค่าจริง |
| `docker-compose.yml` | ใช้ ENV vars, ไม่มี secrets |
| `backend/Dockerfile` | ไม่มี credentials |
| `frontend/Dockerfile` | ไม่มี credentials |
| `.gitignore` | กำหนด exclusion rules |

### 🔍 ตรวจสอบก่อน Push เสมอ

```bash
# ตรวจว่าไม่มีไฟล์ .env ติดไปใน staging
git status

# ดูรายการไฟล์ที่ถูก ignore แล้ว
git ls-files --ignored --exclude-standard

# ค้นหา secrets ที่อาจหลุดไป (หลังจาก git init)
git diff --cached --name-only | xargs grep -l "password\|secret\|token\|key" 2>/dev/null
```

---

## 5. Local Development Setup

### Backend
```bash
cd backend

# สร้าง virtual environment
python -m venv .venv

# Activate (Windows)
.venv\Scripts\activate
# Activate (Linux/macOS)
source .venv/bin/activate

# ติดตั้ง dependencies
pip install -r requirements.txt

# สร้าง .env จาก example แล้วแก้ไขค่า
cp .env.example .env

# รัน development server
uvicorn app.main:app --host 0.0.0.0 --port 8019 --reload
```

### Frontend
```bash
cd frontend

# ติดตั้ง dependencies
npm install

# สร้าง .env.local จาก example แล้วแก้ไขค่า
cp .env.local.example .env.local

# รัน development server
npm run dev
# → http://localhost:3019
```

### ตรวจสอบ Health
- Frontend: http://localhost:3019
- Backend API: http://localhost:8019/health (ตอบ `{"status":"ok","app":"…"}` — ชื่อแอปคือ `APP_NAME`)
- API Docs: http://localhost:8019/docs — **เปิดเฉพาะเมื่อ `ENABLE_API_DOCS=true`** เท่านั้น (default ปิดอยู่
  ทั้ง `/docs`, `/redoc` และ `/openapi.json` จึงตอบ 404 ถ้าไม่ได้เปิด — §3.1, §11)

---

## 6. Docker Deployment

### 6.1 เตรียม Environment Files

> [!IMPORTANT]
> `POSTGRES_PASSWORD` **ไม่มีค่า default แล้ว** — ถ้าไม่กำหนด `docker compose up` จะหยุดทันทีพร้อม error
> `POSTGRES_PASSWORD must be set` เพื่อกันไม่ให้หลุดไปใช้รหัสอ่อน ๆ บน production
> (กำหนดผ่าน root `.env` หรือ environment variable — ตัวอย่างดู §7.3)

```bash
# 1. Root .env — จำเป็นสำหรับ docker-compose interpolation (ต้องมี POSTGRES_PASSWORD)
# 2. Backend
cp backend/.env.example backend/.env
# แก้ไขค่า DATABASE_URL, CORE_API_KEY, SECRET_KEY, CORS_ORIGINS

# 3. Frontend (ถ้าต้องการ override)
cp frontend/.env.local.example frontend/.env.local
# แก้ไข NEXT_PUBLIC_API_URL ให้เป็น URL ที่ container ของ frontend ต่อถึง backend ได้
# (ใน compose ปกติปล่อยเป็น default http://backend:8000 ไม่ต้องตั้ง — ตั้งเฉพาะเมื่อ backend อยู่คนละ host)
```

### 6.2 Build และ Start ทั้งระบบ

```bash
# Build images และ start ทุก service
docker compose up -d --build

# ตรวจสอบ status
docker compose ps

# ดู logs แบบ realtime
docker compose logs -f

# ดู logs เฉพาะ service
docker compose logs -f backend
docker compose logs -f frontend
```

### 6.3 ใช้ PostgreSQL ภายนอก (ไม่ใช้ Docker DB)

หากมี PostgreSQL อยู่แล้วในเซิร์ฟเวอร์หรือใช้ Managed DB:

1. แก้ `backend/.env`:
   ```
   DATABASE_URL=postgresql+asyncpg://USER:PASS@YOUR_DB_HOST:5432/YOUR_DB
   ```
2. แก้ `docker-compose.yml` — ลบ `db` service และ `depends_on.db` ออก
3. Build ใหม่:
   ```bash
   docker compose up -d --build backend frontend redis
   ```

### 6.4 Stop และ Cleanup

```bash
# Stop services (เก็บ volumes/data ไว้)
docker compose stop

# Stop และลบ containers (เก็บ volumes ไว้)
docker compose down

# Stop + ลบ containers + ลบ volumes (ล้างข้อมูลทั้งหมด)
docker compose down -v
```

---

## 7. การเปลี่ยน Port ใน Docker

> [!IMPORTANT]
> Port format ใน Docker คือ `"HOST_PORT:CONTAINER_PORT"`
> - **HOST_PORT** = port บน server ที่ภายนอกเข้าถึงได้
> - **CONTAINER_PORT** = port ภายใน container (ต้องตรงกับ Dockerfile `EXPOSE` และ CMD)

### 7.1 เปลี่ยนเฉพาะ Host Port (แนะนำ)

วิธีนี้ง่ายที่สุด — แก้เฉพาะตัวเลขซ้ายใน `docker-compose.yml`:

```yaml
services:
  backend:
    ports:
      - "9011:8000"   # เปลี่ยน backend ให้เข้าถึงจากภายนอกที่ port 9011 (ภายใน container ยังเป็น 8000)
  frontend:
    ports:
      - "80:3000"     # เปลี่ยน frontend ให้เข้าถึงที่ port 80 (HTTP standard)
  db:
    ports:
      - "5433:5432"   # เปลี่ยน DB port ภายนอกเป็น 5433 (เพื่อไม่ชนกับ DB อื่น)
```

### 7.2 เปลี่ยน Port ทั้งหมด (Container + Host)

ถ้าต้องการรัน backend บน port อื่นใน container ด้วย ต้องแก้ 3 ที่:

**ตัวอย่าง: เปลี่ยน Backend จาก 8000 → 8080**

**1. `backend/Dockerfile`:**
```dockerfile
EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
```

**2. `frontend/next.config.ts`:**
```ts
// ค่า default fallback ถ้าไม่ได้ set ENV
destination: `${process.env.NEXT_PUBLIC_API_URL || "http://localhost:8080"}/api/:path*`
```

**3. `docker-compose.yml`:**
```yaml
backend:
  ports:
    - "8080:8080"
frontend:
  build:
    args:
      NEXT_PUBLIC_API_URL: http://backend:8080  # ชื่อ service + port ที่ container ฟัง
```

### 7.3 ใช้ `.env` ควบคุม Port (Production Best Practice)

สร้างไฟล์ `.env` ที่ root ของโปรเจกต์ (ข้างๆ `docker-compose.yml`):

```bash
# .env (root — สำหรับ docker-compose เท่านั้น)
BACKEND_PORT=8019
FRONTEND_PORT=3019
POSTGRES_PORT=5432
REDIS_PORT=6379
NEXT_PUBLIC_API_URL=https://api.your-domain.com
POSTGRES_USER=corptemp_user
POSTGRES_PASSWORD=your_strong_password
POSTGRES_DB=corptemp_db
```

แล้วใช้ใน `docker-compose.yml`:
```yaml
services:
  backend:
    ports:
      - "${BACKEND_PORT:-8019}:8000"
  frontend:
    ports:
      - "${FRONTEND_PORT:-3019}:3000"
    build:
      args:
        NEXT_PUBLIC_API_URL: ${NEXT_PUBLIC_API_URL:-http://backend:8000}
```

จากนั้น build:
```bash
docker compose --env-file .env up -d --build
```

> [!NOTE]
> ไฟล์ `.env` ที่ root นี้แตกต่างจาก `backend/.env` — ใช้สำหรับ `docker-compose.yml` interpolation
> (ports / public URL) **และ `POSTGRES_PASSWORD` ซึ่งจำเป็น** เพราะ compose ไม่มีค่า default ให้แล้ว
> ส่วน `DATABASE_URL` ที่ backend ใช้จริงยังตั้งใน `backend/.env` ตามเดิม

---

## 8. Production Checklist

### ✅ Security
- [ ] `SECRET_KEY` ถูก generate ใหม่ (ไม่ใช้ค่าจาก example)
- [ ] `COOKIE_SECURE=True` เมื่อใช้ HTTPS
- [ ] `COOKIE_SAMESITE="lax"` หรือ `"none"` ตาม deployment
- [ ] `CORS_ORIGINS` ระบุเฉพาะ domain จริงเท่านั้น (ไม่มี `*`)
- [ ] ไม่มีไฟล์ `.env` ที่มี credentials จริงอยู่บน Git

### ✅ Backend
- [ ] ไม่มี `--reload` flag ใน CMD (Dockerfile production ถูกต้องแล้ว)
- [ ] เข้าใจว่า startup ทำอะไรกับ DB (ดู §14.4): `create_all` + `ALTER TABLE ... IF NOT EXISTS` + `seed_data()`
      ทำ **ทุกครั้งที่ start** (idempotent) และ **Alembic ไม่ได้ถูกใช้กับฐานข้อมูลจริง** (ไม่มี `alembic_version`)
- [ ] Redis เชื่อมต่อได้

### ✅ Frontend
- [ ] `NEXT_PUBLIC_API_URL` ชี้ไปที่ backend ที่ container ของ frontend ต่อถึง (ค่า default ของ compose คือ
      `http://backend:8000`; ถ้า backend อยู่คนละ host ให้ override เป็น URL จริง)
- [ ] Build สำเร็จ (`npm run build` ไม่มี error)
- [ ] `output: "standalone"` อยู่ใน `next.config.ts` แล้ว

### ✅ Database
- [ ] ตั้งค่า Admin account ครั้งแรกหลัง deploy
- [ ] ตั้งค่า LINE credentials ผ่าน Admin UI (ถ้าใช้ LINE feature)

---

## 9. Business Logic — สิ่งที่แต่ละ Webapp ต้องทำเอง

Template นี้วาง **Infrastructure** ไว้พร้อมแล้ว แต่ **Business Logic** ที่ specific กับแต่ละองค์กรต้องพัฒนาเพิ่มเอง:

### 9.1 Authentication & Authorization

Template ให้มา:
- Login ผ่าน FutureSign Core-API (SSO กลาง)
- Role-based access (Admin / Supervisor / User)
- Menu permission ตาม Role

**ต้องทำเพิ่มเอง:**
```
[ ] กำหนด Role เพิ่มตาม business เช่น HR, Finance, Manager
[ ] ตั้งค่า Menu permission แต่ละ Role ผ่าน Admin UI
[ ] เพิ่ม permission check ในระดับ data เช่น "ดู record ได้เฉพาะของ department ตัวเอง"
```

### 9.2 Core Business Features

Template ให้มา:
- โครงสร้างฐานข้อมูลพื้นฐาน
- CRUD pattern ตัวอย่าง (Users, Roles, Menus, Settings)
- Audit Log ระบบ (บันทึกทุก action สำคัญ)

**ต้องทำเพิ่มเอง:**
```
[ ] สร้าง Models ใหม่ตาม business domain เช่น Leave, Document, Inventory
[ ] สร้าง API Routers ใหม่ใน backend/app/
[ ] สร้าง Frontend Pages ใหม่ใน frontend/src/app/dashboard/
[ ] Register router ใหม่ใน main.py
[ ] เพิ่ม seed data ที่จำเป็น (เช่น ประเภทเอกสาร, หมวดหมู่)
```

**ตัวอย่าง เพิ่ม Feature ใหม่ (Leave Request):**
```python
# backend/app/leave_model.py
class LeaveRequest(Base):
    __tablename__ = "leave_requests"
    id: Mapped[uuid.UUID] = ...
    employee_id: Mapped[str] = ...
    leave_type: Mapped[str] = ...  # annual, sick, personal
    start_date: Mapped[date] = ...
    end_date: Mapped[date] = ...
    status: Mapped[str] = ...  # PENDING, APPROVED, REJECTED
    approved_by: Mapped[str | None] = ...

# backend/app/leave_router.py — สร้าง CRUD endpoints

# backend/app/main.py — เพิ่ม:
from app.leave_router import router as leave_router
app.include_router(leave_router, prefix="/api/v1")
```

### 9.3 Notification System

Template ให้มา:
- LINE Binding infrastructure พร้อมใช้
- ตัวอย่าง Push Notification helper

**ต้องทำเพิ่มเอง:**
```
[ ] กำหนด Event ที่จะ trigger notification เช่น "เมื่ออนุมัติ Leave"
[ ] ออกแบบ LINE Message template (Flex Message) ตาม business
[ ] เชื่อม notification กับ workflow เช่น approve → ส่ง LINE แจ้งผู้ขอ
[ ] ตั้งค่า Webhook URL ใน LINE Developer Console
```

**ตัวอย่าง:**
```python
# ในไฟล์ leave_router.py เมื่ออนุมัติ leave
async def approve_leave(leave_id: str, db: AsyncSession, admin_id: str):
    leave = ...  # fetch leave request
    leave.status = "APPROVED"
    
    # ดึง LINE binding ของพนักงาน
    binding = await get_employee_binding(leave.employee_id, db)
    if binding:
        await send_line_push(
            line_user_id=binding.line_user_id,
            message=f"✅ คำขอลาของคุณได้รับการอนุมัติแล้ว ({leave.start_date} - {leave.end_date})"
        )
```

### 9.4 Reporting & Dashboard

Template ให้มา:
- Activity Logs พร้อม filter
- User Management dashboard

**ต้องทำเพิ่มเอง:**
```
[ ] สร้าง Dashboard widgets ตาม KPI ของ business
[ ] สร้าง Report export (CSV/PDF)
[ ] สร้าง Charts สำหรับ data visualization
[ ] Scheduled reports (ถ้าต้องการ)
```

### 9.5 Frontend Pages Pattern

ทุก Feature page ใหม่ควรวางที่:
```
frontend/src/app/dashboard/[feature-name]/page.tsx
```

Pattern มาตรฐานที่ใช้ในโปรเจกต์:
```tsx
"use client"
import { useEffect, useState } from "react"

export default function FeaturePage() {
  const [data, setData] = useState([])
  
  useEffect(() => {
    fetch("/api/v1/your-feature", { credentials: "include" })
      .then(r => r.json())
      .then(setData)
  }, [])
  
  return (
    <div className="space-y-6">
      <h1>Feature Name</h1>
      {/* UI Components */}
    </div>
  )
}
```

---

## 10. LINE OA Integration

### สิ่งที่ Template จัดให้แล้ว (ไม่ต้องทำ)
- ✅ ระบบ Binding (LINE User ID ↔ Employee ID)
- ✅ Admin Dashboard สำหรับ Approve/Reject/Revoke Binding
- ✅ LIFF Register Page สำหรับพนักงาน
- ✅ ตั้งค่า LINE Credentials ผ่าน Admin UI
- ✅ Webhook endpoint โครงสร้างพร้อม

### สิ่งที่ต้องทำในแต่ละ Webapp
1. **สร้าง LINE OA** ใน LINE Developer Console
2. **ตั้งค่า LIFF App** ชี้ Endpoint URL ไปที่ `/liff` ของโปรเจกต์ (prefix ที่คลุมหน้า LIFF ทุกหน้า: `/liff/checkin`, `/liff/history`, `/liff/register` — อย่าตั้งเป็น `/liff/register` หรือ root ของเว็บ ดู `LINE_SETUP_GUIDE.md` ข้อ 2.5)
3. **ตั้งค่า Webhook URL** ชี้ไปที่ `/api/v1/line/webhook`
4. **ใส่ Credentials** ใน Admin Dashboard → Settings → LINE OA
5. **เพิ่ม Business Logic** ใน `line_router.py` เช่น push message events

### ข้อมูลเพิ่มเติม
ดูรายละเอียดได้ที่ [`docs/LINE_SETUP_GUIDE.md`](LINE_SETUP_GUIDE.md)

---

## 11. Photo Storage — ที่เก็บรูปเช็คอิน (งาน 020)

งาน 020 วาง "ชั้นเก็บรูป" ไว้เท่านั้น (ยังไม่มีหน้าอัปโหลด/เช็คอิน) รูปถูกเก็บเป็นไฟล์ในโฟลเดอร์ที่กำหนดจาก
`PHOTO_STORAGE_DIR` และ **อ่านกลับได้ทางเดียว** คือ API ที่ต้องล็อกอิน (`GET /api/v1/attendance/photos/<key>`)
ซึ่งต้องมีสิทธิ์เมนู `attendance-records` (งาน 022 ย้ายจาก `work-profiles` เพราะรูปคือหลักฐานที่ผูกกับตัวบุคคล)
— ไม่มีการ mount โฟลเดอร์เป็น static ใด ๆ และฝั่งมือถือไม่ได้รับ path ตรง ๆ

| ค่า | ความหมาย |
|---|---|
| `PHOTO_STORAGE_DIR` | โฟลเดอร์เก็บรูป — ค่า default `storage/checkin_photos` ซึ่ง **อ้างอิงจากโฟลเดอร์ `backend/`** ไม่ใช่ current working directory ของ process |
| `PHOTO_MAX_BYTES` | ขนาดสูงสุดต่อรูป (ไบต์) — default 5 MB; ค่าที่ไม่ใช่จำนวนเต็มบวกจะถูกปรับเป็นค่า default พร้อม log เตือน 1 บรรทัด |

**รูปแบบไฟล์ที่เก็บ:** `YYYY/MM/DD/<uuid 32 ตัว hex>.<jpg\|png\|webp>` โดยวันที่เป็นวันที่ไทย (Asia/Bangkok)
ชนิดไฟล์ตัดสินจาก **magic bytes** จริง (JPEG/PNG/WebP เท่านั้น) ไม่เชื่อ content-type ที่ client ส่งมา และไม่มีการ
แปลง/ย่อรูป ชื่อไฟล์ไม่มีรหัสพนักงาน ชื่อพนักงาน หรือข้อความที่ผู้ใช้พิมพ์

**การอ่านรูปกลับ (กันการหลุดออกนอกโฟลเดอร์):** key ที่ขอจะถูก `resolve()` (ตาม symlink) แล้วต้องยังอยู่
ในโฟลเดอร์เก็บรูป — key ที่ชี้ _ออกนอก_ โฟลเดอร์แม้ผ่าน symlink จะถูกปฏิเสธพร้อม log 1 บรรทัด และไม่มีการอ่าน
ไฟล์นั้น ปกติรูปอ่านได้ทางเดียวคือ `GET /api/v1/attendance/photos/{key}` ที่ต้องมีสิทธิ์เมนู `attendance-records`
ไม่มี static mount ของโฟลเดอร์รูป

**เพดานการอัปโหลดเช็คอิน (งาน 021) — สองชั้น:**

| ชั้น | เพดาน | เกิดอะไรขึ้นเมื่อเกิน |
|---|---|---|
| ต่อไฟล์รูป | `PHOTO_MAX_BYTES` (default 5 MB) ตรวจจาก magic bytes จริง | รูปไม่ถูกบันทึก (log WARNING) แต่ **การลงเวลายังสำเร็จ** เป็นรายการที่ “ไม่มีรูป” — รูปเป็นข้อมูลประกอบ ไม่ใช่เงื่อนไขของการลงเวลา |
| ต่อคำขอ | middleware ใน `main.py` เทียบ `content-length` กับ `PHOTO_MAX_BYTES + 262144` (slack ของ multipart) ก่อนอ่าน body | ตอบ **413** พร้อมข้อความไทย (เกิน 10 เท่าของเพดานได้อีกข้อความ) endpoint นี้จึง **ไม่ตอบ 422** เพราะทุกฟิลด์เป็น optional โดยตั้งใจ |

### การ mount NAS บน Ubuntu (สำหรับ production)

1. **mount ก่อน start service** — backend สร้างโฟลเดอร์ให้เองถ้ายังไม่มี แต่จะทำได้ก็ต่อเมื่อ mount พร้อมแล้ว
2. **ต้อง mount แบบที่ systemd ไม่บล็อกการบูต** — ใส่ `nofail` ใน `/etc/fstab` (และ `_netdev` ถ้าเป็น network share)
   แล้วผูกหน่วย mount กับ service ของ backend เช่น
   ```ini
   # /etc/systemd/system/workdee-backend.service.d/override.conf
   [Unit]
   RequiresMountsFor=/mnt/nas/workdee
   After=network-online.target
   ```
   ไม่ใส่ `RequiresMountsFor` แล้วระบบอาจ start backend ตอนที่ NAS ยังไม่พร้อม — แอปจะยังทำงานได้
   (ดูข้อถัดไป) แต่จะบันทึกเช็คอินแบบไม่มีรูป
3. **สิทธิ์การเขียนของ service user** — โฟลเดอร์ปลายทางต้องเขียนได้ โดยปกติคือ `chown -R www-data:www-data`
   (หรือ user ที่รัน service) ตัวอย่าง fstab:
   ```
   //nas.local/photos  /mnt/nas/workdee  cifs  credentials=/etc/workdee-nas.creds,uid=www-data,gid=www-data,_netdev,nofail  0  0
   ```
4. **บน Windows** ห้ามใช้ path แบบ `D:\...` กับ service — ให้เป็น path ของ Linux เท่านั้น

### ถ้า storage ใช้ไม่ได้

- แอป **ยังสตาร์ทได้เสมอ** และ log 1 บรรทัด (WARNING) บอกโฟลเดอร์กับสาเหตุ — งานเช็คอินในอนาคตจะบันทึก
  การลงเวลาไว้แล้วติดธงว่า "ไม่มีรูป" (ไม่มีการลงเวลาที่หายไป)
- mount หายระหว่างวันแล้วกลับมา: คำขอถัดไปที่เขียนสำเร็จจะกลับมาทำงานเองโดยไม่ต้อง restart backend
- ตรวจสุขภาพโฟลเดอร์ได้จากบรรทัด `photo storage ready at ...` (INFO) ตอน startup หรือสั่งเรียกฟังก์ชัน
  `photo_storage.check_configured_storage()` ใน backend

### Runtime flags ที่ควรรู้ (งาน 019)

| Flag | Default | ผล |
|---|---|---|
| `ENABLE_API_DOCS` | `false` | เปิด `/docs`, `/redoc`, `/openapi.json` — **ปิดไว้ใน production** เปิดเฉพาะตอนพัฒนา |
| `SQL_ECHO` | `false` | พิมพ์ทุกคำสั่ง SQL ลง log — เปิดเฉพาะตอน debug (log จะใหญ่และช้า) |

ทั้งสองค่าถือว่า "เปิด" เฉพาะ `1, true, yes, on, t, y` (ไม่สนตัวพิมพ์) ค่าอื่นถือเป็นปิด — พิมพ์ผิดจึงไม่ทำให้
แอปเริ่มไม่ได้

> [!NOTE]
> **Retention/cleanup ยังไม่ได้ทำ** — ยังไม่มีงานลบรูปตามอายุ เพราะระยะเวลาเก็บเป็นข้อตัดสินใจ PDPA ที่ยังไม่สรุป
> (ดู `docs/03-phase0-risk-pdpa.md`) ตอนนี้รูปจะถูกเก็บไว้จนกว่างานนั้นจะเสร็จ
> นอกจากนี้ยังไม่ได้ลบ EXIF/GPS ออกจากรูปในขั้นตอนนี้ — เป็นประเด็นที่ต้องตัดสินใจในงานเช็คอิน

---

## 12. รายการลงเวลา และการตรวจสอบยอมรับ/ไม่ยอมรับ (งาน 022)

งาน 022 เพิ่มหน้าจอฝ่ายบุคคลสำหรับดูรายการลงเวลาและเคลียร์รายการที่มีธง พร้อมเมนูใหม่
**"รายการลงเวลา"** (key `attendance-records` อยู่ใต้กลุ่ม Operation — เป็นงานประจำของ HR ไม่ใช่หน้าตั้งค่า)

| Endpoint | สิทธิ์ | ทำอะไร |
|---|---|---|
| `GET /api/v1/attendance/checkins` | `attendance-records` | รายการ + ตัวกรอง (ช่วงวันที่, รหัส/ชื่อพนักงาน, ธง, สถานะเวลา, สถานะตำแหน่ง, สถานะตรวจ, `has_flags`) + แบ่งหน้า |
| `GET /api/v1/attendance/checkins/summary` | `attendance-records` | ตัวเลขบนชิป (ทั้งหมด/ปกติ/รอตรวจ/ยอมรับแล้ว/ไม่ยอมรับ + แยกตามธง) ค่าเริ่มต้น = วันนี้ (Asia/Bangkok) |
| `GET /api/v1/attendance/checkins/{id}` | `attendance-records` | รายละเอียดหนึ่งรายการ รวมพิกัดและ `photo_url` |
| `PATCH /api/v1/attendance/checkins/{id}/review` | `attendance-records` | ยอมรับ (`ACCEPTED`) หรือไม่ยอมรับ (`REJECTED` — **ต้องระบุเหตุผล**) |
| `POST /api/v1/attendance/checkins/review-bulk` | `attendance-records` | ยอมรับหลายรายการพร้อมกัน (สูงสุด 100) — ไม่ยอมรับเป็นกลุ่มไม่ได้ เพราะต้องมีเหตุผลรายตัว |
| `GET /api/v1/attendance/photos/{key}` | `attendance-records` | รูปหลักฐานของรายการนั้น |

**ความหมาย:** `ACCEPTED` = รายการนี้ถูกต้อง ธงอธิบายได้ · `REJECTED` = ไม่นับรายการนี้ (ต้องระบุเหตุผล)
การตรวจสอบ **ไม่แก้ข้อมูลฝั่งพนักงานและไม่แจ้งเตือนพนักงาน** และเขียน `audit_logs` แบบ `ATTENDANCE_REVIEW`
โดยเก็บแค่ความยาวของเหตุผล ไม่เก็บข้อความเหตุผล ไม่เก็บพิกัด และไม่เก็บชื่อไฟล์รูป

**การย้ายสิทธิ์ (breaking change ที่ตั้งใจ):** เดิมทั้ง `GET /attendance/checkins` และ
`GET /attendance/photos/{key}` ใช้ key `work-profiles` ตอนนี้ใช้ `attendance-records` — ถ้า Role ไหนเคยดูรูปได้
เพราะมี `work-profiles` ต้องไปให้สิทธิ์เมนู `รายการลงเวลา` เพิ่มที่ Admin UI (Roles & Permissions)
Role `Admin` ได้สิทธิ์อัตโนมัติจาก seed ตอน startup

> [!NOTE]
> งาน 022 ยังไม่ทำ export/CSV, กราฟ, การแจ้งเตือนพนักงาน และการลบรูปตามอายุ
> (ดูข้อ 11) — เหล่านี้เป็นงานถัดไป

### ส่งออกไฟล์ CSV (งาน 024)

ปุ่ม **"ส่งออกไฟล์"** (ข้างช่วงวันที่) เปิดหน้าต่างให้เลือก **รายละเอียดรายการ** (หนึ่งแถวต่อการลงเวลาหนึ่งครั้ง)
หรือ **สรุปรายวัน** (หนึ่งแถวต่อพนักงานหนึ่งคนต่อหนึ่งวัน) พร้อมแก้ช่วงวันที่ได้ในหน้าต่างนั้น

- **รายการที่นับ:** ค่าเริ่มต้นนับเฉพาะรายการที่ตัดสินแล้ว — `CLEAN` (ไม่มีอะไรต้องตรวจ) และ `ACCEPTED`
  (ยอมรับแล้ว) ถ้าต้องการรวม `PENDING_REVIEW` (รอตรวจ) ต้องติ๊ก **"รวมรายการที่รอตรวจ"** และ `REJECTED`
  (ไม่ยอมรับ) จะออกในไฟล์เฉพาะเมื่อติ๊ก **"รวมรายการที่ไม่ยอมรับ"** — ทุกแถวมีคอลัมน์ "สถานะตรวจ"
  ภาษาไทยกำกับ จึงไม่มีทางเข้าใจผิดว่ารายการที่ยังไม่ตรวจคือรายการที่อนุมัติแล้ว
- **รูปแบบไฟล์:** UTF-8 **มี BOM** เพื่อให้ Excel แสดงภาษาไทยถูกต้อง · ข้อความที่ขึ้นต้นด้วย `= + - @`
  (หรือ TAB/CR) ถูกเติม `'` นำหน้าเพื่อกันสูตรอันตราย · เครื่องหมายจุลภาค/อัญประกาศ/ขึ้นบรรทัดใหม่ในหมายเหตุ
  ถูก quote ตามมาตรฐาน CSV · เวลาเป็นเขตเวลาไทย `HH:MM:SS` และวันที่เป็น `YYYY-MM-DD`
  ชื่อไฟล์เป็น ASCII เช่น `attendance-detail_2026-09-01_2026-09-30.csv`
- **ข้อมูลส่วนบุคคล:** ไฟล์ **ไม่มีพิกัด ไม่มีชื่อ/ที่อยู่ไฟล์รูป และไม่มี LINE user id** —
  มีเฉพาะสิ่งที่ฝ่ายเงินเดือนต้องใช้ (รหัสพนักงาน ชื่อ แผนก เวลา ผลการตรวจ)
- **เพดานและสิทธิ์:** ครั้งละไม่เกิน 50,000 แถว เกินกว่านั้นได้ 422 พร้อมข้อความไทยให้ลดช่วงวันที่
  ช่วงวันที่ใช้กติกาเดิมของหน้ารายการ (เริ่ม ≤ สิ้นสุด, ไม่เกิน 92 วัน) และใช้สิทธิ์เมนู `attendance-records`
  เดิม — ไม่มีเมนูหรือสิทธิ์ใหม่
- **การตรวจสอบย้อนหลัง:** ทุกครั้งที่ดาวน์โหลด **สำเร็จ** เขียน `audit_logs` 1 แถว `ATTENDANCE_EXPORT`
  (ชนิดไฟล์ ช่วงวันที่ จำนวนแถว และตัวเลือกที่ติ๊ก — ไม่มีรหัสพนักงานและไม่มีเนื้อหาในไฟล์)
  ถ้าการดาวน์โหลดถูกตัดกลางทาง จะไม่มีการเขียน audit เลย

---

## 13. Session และการตัดสิทธิ์ทันที (งาน 023)

**Session ทำงานอย่างไร:** token ทั้งคู่ (access / refresh) ออกโดย Core-API ไม่ใช่ backend นี้ — backend เพียง
เก็บลง cookie แบบ httpOnly (`access_token`, `refresh_token`) โดย **อายุ cookie ของ access = อายุสูงสุดของ session
(`SESSION_MAX_AGE_MINUTES`, ค่าเริ่มต้น 60 นาที)** และ cookie ของ refresh = `REFRESH_TOKEN_EXPIRE_SECONDS` (7 วัน)
ส่วนอายุจริงของตัว token เป็นของ Core-API (วัดได้ 30 นาที — ดูหมายเหตุท้ายหัวข้อ) การยืนยันตัวตนทุกคำขอ =
`GET /api/v1/auth/me` ที่ Core-API (ถ้า Core-API ปิด → 401) และ refresh token ถูกเก็บใน Redis ที่คีย์
`<employee_id>:refresh_token` ซึ่งเป็นด่านยกเลิก session ที่ลบทันที (logout / ลบผู้ใช้ / ปิดใช้งาน / ครบโควตา)

**ต่ออายุอัตโนมัติได้ไม่เกิน 3 ครั้ง แล้วต้อง login ใหม่ (งาน 028):** เมื่อ access token หมดอายุ หน้าเว็บจะเรียก
`POST /auth/refresh` ให้เองโดยไม่รบกวนผู้ใช้ โดยมีเพดานสองชั้นที่บังคับใช้ที่ฝั่ง backend:

| ตัวนับ | ค่าเริ่มต้น | เปลี่ยนที่ |
|---|---|---|
| จำนวนครั้งที่ต่ออายุได้ต่อการ login 1 ครั้ง | 3 (`SESSION_MAX_RENEWALS`) | `backend/.env` หรือค่า default ใน `app/config.py` |
| เวลารวมสูงสุดของการ login 1 ครั้ง | 60 นาที (`SESSION_MAX_AGE_MINUTES`) | เหมือนกัน (แก้ที่เดียว) |

- เก็บตัวนับ (`renewals`, `started_at`) ไว้ใน Redis ที่คีย์ `<employee_id>:session_meta` และรีเซ็ตทุกครั้งที่ login ใหม่
- ครั้งที่ 4 หรือเมื่อเลย 60 นาที → `POST /auth/refresh` ตอบ **401**, ล้าง cookie ทั้งคู่, ลบทุกคีย์ของ session นั้น
  และหน้าเว็บพาไป `/login?expired=1` พร้อมข้อความ "เซสชันหมดอายุแล้ว กรุณาเข้าสู่ระบบใหม่อีกครั้ง" (ไม่มีลูป ไม่มีหน้าเปล่า)
- `/auth/*` หาเจ้าของ session จาก **refresh token ของผู้เรียกเอง** (คีย์ `refresh_owner:<sha256>` → employee id)
  ไม่ได้เชื่อ `sub` ใน cookie ของ access token อีกต่อไป เพราะ WorkDee ไม่มีกุญแจเซ็นของ Core-API
  การปลอม cookie จึงได้ 401 และไม่สามารถไปลบ session ของคนอื่นได้ (ดู `028-report.md`)
- **ตัวนับต่อรหัสพนักงาน ไม่ใช่ต่ออุปกรณ์**: เครื่องที่ 2 ของคนเดียวกันจะใช้ตัวนับก้อนเดียวกัน (Redis เก็บ refresh token
  ต่อ employee id ตัวเดียวอยู่แล้ว) และการ login ซ้ำจะแทนที่ session เดิม
- การหมุน refresh token ของ Core-API ไม่ถือเป็นการ login ใหม่ — ตัวนับไม่ถูกรีเซ็ต
- สองแท็บที่ต่ออายุพร้อมกันนับเป็น **1 ครั้ง** (มี marker ต่อ token และมีช่วงผ่อนผันสั้น ๆ ให้แท็บที่สองตอบ 200 แบบไม่ตั้ง cookie ใหม่)
- logout / ลบผู้ใช้ / ปิดใช้งาน จะลบคีย์ทั้งหมดของ session (refresh token + ตัวนับ + index) ทันที

**การตัดสิทธิ์ (delete / ปิดใช้งาน / ย้าย role) มีผลเมื่อไร:**

| การกระทำของ HR | ผลกับคนนั้นทันที |
|---|---|
| ลบผู้ใช้ (`DELETE /users/{id}`) | คำขอถัดไปได้ **401** ทุกเส้นทางที่ใช้ session → หน้าเว็บพาไป `/login`, บันทึก session ใน Redis ถูกลบทันที |
| ปิดใช้งาน (`PATCH /users/{id}/status {is_active:false}`) | เหมือนการลบ (ยังไม่ลบแถวแต่ถูกตัดสิทธิ์เท่ากัน) และลบบันทึก session ทันที |
| เปลี่ยน role / ถอดสิทธิ์เมนู | มีผลกับคำขอถัดไปทันที ไม่ต้อง login ใหม่ (อ่านสิทธิ์จาก DB ทุกครั้ง) |
| refresh token เก่า | ถูกใช้ต่อไม่ได้ — คำขอ refresh ของคนที่ถูกตัดสิทธิ์ได้ 401 และทุกคีย์ของ session ถูกลบทิ้ง |

ด่านนี้คือ `session_is_live()` ใน `backend/app/dependencies.py` (เรียกจาก `get_current_user_id` และจาก
`POST /auth/refresh`) — เป็นการอ่าน `local_users` **1 ครั้งต่อคำขอ** ไม่มี cache เพราะถ้า cache แล้วการตัดสิทธิ์
จะช้า ฝั่งพนักงาน (LIFF) ก็ใช้เงื่อนไขเดียวกันใน `get_bound_employee` → คนที่ถูกลบ/ปิดใช้งานจะลงเวลาไม่ได้
(ได้ข้อความไทย "บัญชีพนักงานของคุณถูกปิดการใช้งานแล้ว กรุณาติดต่อฝ่ายบุคคล" และไม่มีการเขียนข้อมูลใด ๆ)

**สองจุดที่ควรรู้ (พฤติกรรมที่ตั้งใจ):**
- **เปิดใช้งานกลับ (re-activate)**: ในเบราว์เซอร์จริง ผู้ใช้ต้อง **login ใหม่** เพราะคำขอ refresh ที่ล้มเหลวระหว่างถูกตัดสิทธิ์
  ได้ล้าง cookie ทั้งคู่ไปแล้ว (ทดสอบจริงในเบราว์เซอร์ 2 session) แต่ถ้าเป็น client ที่ไม่สนใจ `Set-Cookie`
  (เช่นชุดทดสอบ API) access token เดิมยังใช้ได้จนหมดอายุ โดย refresh token ถูกลบไปแล้ว
  ส่วนกรณีลบแล้วสร้างใหม่ (re-provision) employee_id เดิม จะไม่รับ token ที่ออกก่อนการลบ
  (เทียบ `iat` กับ `created_at` ของแถวใหม่ — ยอมรับ clock skew 60 วินาที)
- **กันการล็อกตัวเองออก**: ลบ/ปิดใช้งานบัญชีตัวเอง หรือทำให้เหลือผู้ดูแลระบบ (role `Admin`) ที่ใช้งานอยู่น้อยกว่า 1 คน
  จะถูกปฏิเสธด้วยข้อความไทย และต้องเป็น role `Admin` เท่านั้นที่ถือว่าเป็นผู้ดูแลระบบ

> [!NOTE]
> ไม่มี token blacklist และไม่ได้เก็บ state เพิ่ม — การตัดสิทธิ์อาศัยข้อเท็จจริงในฐานข้อมูลเพียงอย่างเดียว
> ส่วน access token ที่ยังไม่หมดอายุ "ตาย" ตามด่านนี้ทุกคำขอ ไม่ต้องรอ exp

> [!NOTE]
> **งาน 028 แก้ข้อจำกัดเดิมของงาน 023 แล้ว:** เดิม cookie `access_token` มีอายุเท่ากับตัว token (15 นาที) ทำให้
> เบราว์เซอร์ทิ้ง cookie ก่อนที่ `/auth/refresh` จะได้ใช้ และ session ที่ idle ต้อง login ใหม่เสมอ ตอนนี้ cookie
> อยู่ได้ตลอดเพดาน session (60 นาที) แต่ตัว token ข้างในยังหมดอายุตาม Core-API และทุกเส้นทางที่ต้องยืนยันตัวตน
> ยังปฏิเสธ token ที่หมดอายุ (พิสูจน์ใน `028-report.md`) ข้อจำกัดที่เหลือ: (1) `ACCESS_TOKEN_EXPIRE_SECONDS`
> ในระบบนี้ (900 วินาที) เป็น "ข้อสมมติ" ของ WorkDee ไม่ใช่ค่าจริงของ Core-API ซึ่งวัดได้ 1800 วินาที —
> ไม่มีโค้ดของแอปอ่านค่านี้และเพดาน 60 นาทีก็ไม่ผูกกับมัน จึงไม่มีอะไรต้องไปแก้ใน `.env`; งาน 041 เก็บค่าไว้
> เพราะชุดทดสอบใน `.scratch/` ใช้เป็นอายุ token ปลอมเท่านั้น (2) session ใหม่ใช้ระบบนี้
> ตั้งแต่วันที่ deploy — session ที่ login ก่อนหน้านั้นไม่มีตัวนับ จึงต้อง login ใหม่หนึ่งครั้ง

---

## 14. Runtime facts — สิ่งที่ต้องรู้ก่อน deploy (งาน 033)

หัวข้อนี้รวบข้อเท็จจริงที่ตรวจจากโค้ดจริง เมื่อ 2026-09-30 (งาน 033) — ใช้ตอบคำถามว่า “ของจริงเป็นอย่างไร”
โดยไม่ต้องไปอ่านโค้ดซ้ำ

### 14.1 บริการภายนอกที่ต้องมี

| บริการ | จำเป็น | ใช้ทำอะไร |
|---|---|---|
| PostgreSQL | ✅ | ฐานข้อมูลหลัก (`DATABASE_URL`) — startup สร้าง/ซ่อม schema เอง (ข้อ 14.4) |
| Redis | ✅ | เก็บ session และ refresh token (ข้อ 14.3) — ถ้า Redis ล่ม การ login และการต่ออายุจะไม่ทำงาน |
| FutureSign Core-API | ✅ | ยืนยันตัวตนและเป็นแหล่งข้อมูลพนักงาน (`CORE_API_URL`, `CORE_API_KEY`) ทุกคำขอที่ต้องยืนยันตัวตนจะถาม Core-API (`GET /api/v1/auth/me`) — Core-API ปิด = 401 |
| LINE Messaging API | ⬜ | ใช้เฉพาะฟีเจอร์ LINE (ผูกบัญชี, rich menu, push) ไม่ตั้งค่าก็ใช้ส่วนอื่นได้ — host แก้ได้ผ่าน `LINE_API_BASE`/`LINE_DATA_API_BASE` |
| Oracle | ❌ | **ไม่ใช้** — ข้อมูลพนักงานทั้งหมดมาจาก Core-API (ดู §3.1) |

### 14.2 พอร์ตที่ใช้

| สิ่งที่รัน | พอร์ตเริ่มต้น | หมายเหตุ |
|---|---|---|
| Frontend (dev) | 3019 | `npm run dev` → `next dev -p 3019` |
| Frontend (container) | 3000 | `ENV PORT=3000` ใน Dockerfile; compose map `${FRONTEND_PORT:-3019}:3000` |
| Backend (dev) | 8019 | `uvicorn app.main:app --port 8019` — §5 ใส่ `--reload` เป็นตัวเลือก; ถ้าไม่ใส่ ต้อง restart เองเมื่อแก้โค้ดใต้ `backend/app/` (route ใหม่จะยัง 404 จนกว่าจะ restart) |
| Backend (container) | 8000 | `CMD uvicorn … --port 8000` (ไม่มี `--reload`); compose map `${BACKEND_PORT:-8019}:8000` |
| PostgreSQL | 5432 | ตาม `DATABASE_URL` |
| Redis | 6379 | ตาม `REDIS_URL` |

### 14.3 คีย์ใน Redis ที่ session ใช้ (งาน 023/028)

| คีย์ | อายุ | เก็บอะไร |
|---|---|---|
| `<employee_id>:refresh_token` | `REFRESH_TOKEN_EXPIRE_SECONDS` (7 วัน) | refresh token ปัจจุบัน — ลบคีย์นี้ = ตัดสิทธิ์ทันที |
| `<employee_id>:session_meta` | `SESSION_MAX_AGE_MINUTES` (60 นาที) | ตัวนับ `renewals` และ `started_at` (รีเซ็ตทุกครั้งที่ login ใหม่) |
| `<employee_id>:refresh_fingerprints` | 7 วัน | ลายนิ้วมือของ token ที่ถูกหมุนไปแล้ว (ใช้ตรวจ refresh token เก่า) |
| `refresh_owner:<sha256>` | 7 วัน | index ย้อนกลับ: token → employee id (ใช้หาเจ้าของ session ตอน refresh/logout) |
| `refresh_prev:<sha256>` | 15 วินาที | เพิ่งหมุนไป — ให้แท็บที่สองได้คำตอบ “ต่ออายุแล้ว” ไม่ใช่ error |
| `refresh_renewed:<sha256>` | 15 วินาที | marker กันสองแท็บที่ต่ออายุพร้อมกันถูกนับเป็น 2 ครั้ง |

logout / ลบผู้ใช้ / ปิดใช้งาน / ครบโควตา → ลบคีย์ทั้งหมดของ session นั้นพร้อมกัน (ดู §13)

### 14.4 สิ่งที่ startup ทำกับฐานข้อมูล (ทุกครั้งที่ start, idempotent)

1. `Base.metadata.create_all` — สร้างตาราง/คอลัมน์ที่ยังไม่มี
2. `ALTER TABLE … ADD COLUMN IF NOT EXISTS`: `line_bindings.revoke_reason`, `app_settings.line_channel_access_token/line_channel_secret/line_liff_id/line_basic_id`, คอลัมน์ตรวจของ HR ใน `attendance_checkins`
3. ซ่อม `audit_logs` (เพิ่มคอลัมน์ที่ขาด) — **ไม่ drop ไม่สร้างใหม่** ประวัติเดิมจึงรอดทุกครั้งที่ start
4. `line_bindings`: สร้าง unique index ของคู่ที่ยัง active (1:1) และ drop unique **constraint แบบเก่า** ที่อาจค้างจาก install รุ่นก่อน
5. `attendance_checkins`: index “1 ครั้ง/รอบ/วัน” + index ของหน้าค้นหา (งาน 022)
6. `seed_data()` — เติมเมนู/สิทธิ์/ค่าเริ่มต้นที่ขาด (Admin ได้เมนูอัตโนมัติ) — ทำงานทุกครั้งที่ start
7. log 1 บรรทัดเรื่องโฟลเดอร์รูป (`photo storage ready at …` = INFO, ใช้ไม่ได้ = WARNING: แอปยัง start ได้)

> [!IMPORTANT]
> **Alembic มีอยู่ในโปรเจกต์ (`backend/alembic/`) แต่ไม่ถูกใช้กับฐานข้อมูลจริง** — ไม่มีตาราง `alembic_version`
> และ startup ไม่เรียก `alembic upgrade` การเปลี่ยน schema ระหว่างงานที่ผ่านมาจึงอยู่ในรูป `create_all` +
> inline `ALTER TABLE` (ข้อ 1-5) ถ้าจะเริ่มใช้ Alembic ต้องทำ baseline ให้ตรงกับ schema ปัจจุบันก่อน

### 14.5 เส้นทางที่ไม่ต้องล็อกอิน (frontend middleware)

`frontend/src/proxy.ts` (Next 16 middleware) ตรวจ cookie `access_token` **ทุกเส้นทาง** ยกเว้น:

| ผ่านได้เสมอ | เพราะ |
|---|---|
| `/login` | หน้าล็อกอินเอง |
| `/liff/**` | พนักงานเปิดจาก LINE และยืนยันตัวตนด้วย LINE ID token ไม่ใช่ session ของ dashboard |
| `/api/**`, `/_next/static/**`, `/_next/image/**`, `/favicon.ico` | ไม่อยู่ใน matcher ของ middleware |

ที่เหลือ (รวม `/dashboard/**` และ **`/theme-preview`**) ถ้าไม่มี cookie จะถูก redirect ไป `/login` และถ้ามี cookie
แล้วเปิด `/login` จะถูกพาไป `/dashboard`

### 14.6 ค่าที่ตั้งได้แต่ “ไม่มีผล”

| ค่า | สถานะ |
|---|---|
| `APP_ENV` | ไม่มีโค้ดส่วนไหนอ่าน (มีไว้บอกชื่อ environment เฉย ๆ) — ตัดสินใจว่าจะเก็บหรือเอาออกยังค้างอยู่ |
| `ACCESS_TOKEN_EXPIRE_SECONDS` | ไม่มีโค้ดของแอปอ่านเช่นกัน — อายุ access token เป็นของ Core-API (วัดได้ 1800 วินาที) ส่วน cookie ของ WorkDee อายุเท่า `SESSION_MAX_AGE_MINUTES` (§13) ที่ยังลบไม่ได้เพราะชุดทดสอบใน `.scratch/` ใช้เป็นอายุ token ปลอม |

---

## 15. ตัวอ่านเมลใบลา (Bplus e-leave) — งาน 068

สคริปต์เดี่ยวที่อ่านกล่องเมลที่ WorkDee กำหนดไว้ **read-only** แล้วเก็บรายการใบลาลงตาราง
`leave_mail_items` เป็นงานหนึ่งรอบ (ไม่ใช่ service ที่ค้างอยู่ ไม่ใช้ FastAPI ไม่ใช้คิว) รันทุก 5 นาที
ด้วย systemd timer หรือ cron

```bash
# รันจากโฟลเดอร์ backend ด้วย python ของ venv
/opt/workdee/backend/.venv/bin/python -m app.leave_mail_poller            # อ่านจริง + เขียน DB
/opt/workdee/backend/.venv/bin/python -m app.leave_mail_poller --dry-run  # อ่านอย่างเดียว พิมพ์แค่ตัวเลข ไม่เขียน DB
```

- **exit code:** `0` = ปกติ (รวมถึง "ไม่มีเมลใหม่" และ "มีรอบอื่นทำงานอยู่"), `2` = ตั้งค่าไม่ครบ/ปฏิเสธ plaintext, `3` = ต่อหรือล็อกอินไม่ได้
- **log:** stdout/stderr เป็น "จำนวน" เท่านั้น (ไม่มีชื่อ รหัสพนักงาน เหตุผล หรือลิงก์) — ใต้ systemd ดูด้วย `journalctl -u workdee-leave-mail`
- **โหมด plaintext:** ถ้า `LEAVE_MAIL_IMAP_SECURITY=none` ตัวอ่านจะ**ปฏิเสธไม่ล็อกอิน** จนกว่าจะตั้ง `LEAVE_MAIL_ALLOW_PLAINTEXT=true` และเมื่อล็อกอินจะ log คำเตือน 1 บรรทัดต่อรอบ — **ไม่มีการปิดการตรวจ certificate จากค่าใด ๆ**
- **ความคืบหน้า:** เก็บ UID ล่าสุดกับ `UIDVALIDITY` ของโฟลเดอร์ไว้ใน DB (`leave_mail_state`); ถ้า `UIDVALIDITY` เปลี่ยน จะสแกนใหม่เฉพาะภายใน `LEAVE_MAIL_BACKFILL_DAYS` วัน และกันซ้ำด้วย `message_id` (unique)
- **ยังไม่ติดตั้งอะไรบนเครื่องใด ๆ** — ตัวอย่างด้านล่างให้ผู้ดูแลระบบเป็นคนติดตั้งเอง

### 15.1 ค่าที่ต้องตั้ง (`backend/.env`)

| ค่า | ความหมาย |
|---|---|
| `LEAVE_MAIL_IMAP_HOST` | โฮสต์ IMAP ของกล่องรับ |
| `LEAVE_MAIL_IMAP_PORT` | พอร์ต (default `143`) |
| `LEAVE_MAIL_IMAP_SECURITY` | `ssl` \| `starttls` \| `none` |
| `LEAVE_MAIL_USER` / `LEAVE_MAIL_PASSWORD` | บัญชีของกล่องรับ |
| `LEAVE_MAIL_FOLDER` | โฟลเดอร์ (default `INBOX`) |
| `LEAVE_MAIL_SENDER` | ที่อยู่ผู้ส่งเต็มที่ใช้กรอง (`HEADER From`) |
| `LEAVE_MAIL_ALLOW_PLAINTEXT` | ต้องเป็น `true` ก่อนอนุญาต `security=none` (default `false`) |
| `LEAVE_MAIL_BACKFILL_DAYS` | จำนวนวันย้อนหลังที่นำเข้าเมื่อรันครั้งแรก/หลัง `UIDVALIDITY` เปลี่ยน (default `30`) |
| `LEAVE_NOTIFY_ENABLED` | เปิด/ปิดระยะแจ้งเตือนผ่าน LINE (default `false` — ปิดอยู่จะไม่ส่งและไม่บันทึก) |
| `LEAVE_NOTIFY_MAX_AGE_HOURS` | รายการที่เก่ากว่านี้จะถูกบันทึกเป็น `skipped_too_old` ไม่ส่ง (default `48`) |
| `LEAVE_NOTIFY_ONLY_EMPLOYEES` | allowlist สำหรับโหมดนำร่อง: employee id คั่นด้วย comma — ว่าง = แจ้งทุกคน (งาน 071) |
| `PAYSLIP_NOTIFY_ENABLED` | เปิด/ปิดระยะแจ้งเตือนสลิปเงินเดือน — สวิตช์แยกจากใบลา (default `false`) |
| `PAYSLIP_PORTAL_URL` | ลิงก์ระบบ HR ที่ใส่ในข้อความสลิป — ว่าง = ส่งเฉพาะบรรทัดแรก (งาน 072) |

### 15.2 ตัวอย่าง systemd (ทุก 5 นาที)

```ini
# /etc/systemd/system/workdee-leave-mail.service
[Unit]
Description=WorkDee — อ่านเมลใบลา (Bplus e-leave) หนึ่งรอบ
After=network-online.target

[Service]
Type=oneshot
User=www-data
WorkingDirectory=/opt/workdee/backend
ExecStart=/opt/workdee/backend/.venv/bin/python -m app.leave_mail_poller
StandardOutput=journal
StandardError=journal
```

```ini
# /etc/systemd/system/workdee-leave-mail.timer
[Unit]
Description=เรียกตัวอ่านเมลใบลาทุก 5 นาที

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
Unit=workdee-leave-mail.service

[Install]
WantedBy=timers.target
```

```bash
systemctl daemon-reload
systemctl enable --now workdee-leave-mail.timer
journalctl -u workdee-leave-mail -n 40 --no-pager   # ดู log (ตัวเลขเท่านั้น)
```

### 15.3 ตัวอย่าง cron (ทางเลือก)

```cron
*/5 * * * * cd /opt/workdee/backend && ./.venv/bin/python -m app.leave_mail_poller >> /var/log/workdee-leave-mail.log 2>&1
```

### 15.4 การแจ้งเตือนผ่าน LINE (งาน 070)

หลังอ่านเมลรอบหนึ่ง ตัวอ่านจะรัน **ระยะแจ้งเตือน** ต่อ: `REQUEST` → แจ้ง **ผู้อนุมัติที่ระบุในเมล** ว่า
มีใบลารออนุมัติ · `RESULT` → แจ้ง **พนักงาน** ว่าอนุมัติแล้ว (หรือมีผลพิจารณาแล้ว) · `CANCEL` → แจ้ง
**ผู้ขอ** ว่าถูกยกเลิก ทุกครั้งที่พยายามจะบันทึกผลลงตาราง `leave_notifications` (รวมทุกกรณีที่ข้าม เช่น
ยังไม่ผูกบัญชี/ไม่ใช่เพื่อน/เก่าเกิน) เพื่อใช้ทำรายงานการลาภายหลัง

> [!NOTE]
> ตั้งแต่ **งาน 074** ข้อความที่ส่งไม่ใช่ข้อความล้วนอีกต่อไป แต่เป็น **การ์ด Flex รวมรายการต่อคนต่อรอบ**
> — ดู §15.7

- **ค่าใหม่:** `LEAVE_NOTIFY_ENABLED` (default `false` — ปิดอยู่จะไม่ส่งและไม่บันทึก) และ
  `LEAVE_NOTIFY_MAX_AGE_HOURS` (default `48`)
- **ออปชันเพิ่ม:** `--no-notify` (อ่านเมลอย่างเดียว) · `--send-test-notice <employee_id>`
  (ส่งข้อความทดสอบ 1 ข้อความไปยัง binding ที่อนุมัติแล้ว พิมพ์แค่ผลลัพธ์ ไม่เขียน DB — ผู้ใช้เป็นคนรันเอง) และ
  `--send-test-card <employee_id>` (ส่งการ์ด Flex ตัวอย่าง — ดู §15.7)
- **โควตา:** แผนของ LINE OA เป็นตัวกำหนดจำนวน push ที่ส่งได้ (ผู้ใช้จะซื้อแผนเสียเงินเอง — ไม่บันทึก
  ตัวเลขในระบบ)
- ความล้มเหลวของ LINE ไม่ย้อนกลับรายการที่บันทึกไว้แล้ว (แต่ละการแจ้งเตือนเป็น transaction ของตัวเอง)
  และ **ไม่มี token หรือรหัสผ่านใน log หรือฐานข้อมูล**

```bash
# ตัวอย่าง
/opt/workdee/backend/.venv/bin/python -m app.leave_mail_poller --no-notify              # อ่านเมลอย่างเดียว
/opt/workdee/backend/.venv/bin/python -m app.leave_mail_poller --send-test-notice <employee_id> # ทดสอบ LINE
```

### 15.5 โหมดนำร่องผู้ใช้คนเดียว (งาน 071)

`--pilot-history N` (N = 1..10; เกิน 10 → exit 2) ดึงเมลจากผู้ส่งล่าสุด N ฉบับโดย **ข้ามหน้าต่าง 48 ชั่วโมง**
และเก็บ/แจ้งเฉพาะรายการที่เกี่ยวกับ employee id ใน `LEAVE_NOTIFY_ONLY_EMPLOYEES` เท่านั้น (คนนอกลิสต์ถูก
**นับแต่ไม่เก็บและไม่ส่ง** — ยกเลิกนำร่องภายหลังจะแจ้งตามปกติ) รายการที่ส่งในโหมดนี้จะติด **ป้ายสีเทา `ทดสอบ`**
บนหัวการ์ด (ข้อความล้วนสำรอง ตาม §15.7 ยังคงคั่นหน้าด้วย `[ทดสอบ] `) และ
บันทึก `outcome_detail = pilot_history` · โหมดนี้ **ไม่แตะ** `leave_mail_state` (UID/UIDVALIDITY ของ poll
ปกติคงเดิม) · ต้องมี `LEAVE_NOTIFY_ONLY_EMPLOYEES` (ว่าง → exit 2) และถ้า `LEAVE_NOTIFY_ENABLED=false`
จะเก็บอย่างเดียวแล้วรายงานว่าจะส่งอะไร

```bash
python -m app.leave_mail_poller --pilot-history 10 --dry-run   # ดูว่าจะเก็บ/ส่งอะไร ไม่เขียน ไม่ยิง LINE
python -m app.leave_mail_poller --pilot-history 10             # เก็บ + แจ้งจริง
```

> [!WARNING]
> **ห้ามรัน poll ปกติกับกล่องเมลอื่นที่ไม่ใช่กล่อง production** — ถ้าต้องดึงจากกล่องส่วนตัว ให้ใช้
> `--pilot-history` เท่านั้น แล้วคืนค่า `LEAVE_MAIL_*` ใน `.env` กลับเป็นกล่อง production ให้เรียบร้อย

`LEAVE_NOTIFY_ONLY_EMPLOYEES` ต้องเป็นตัวเลขล้วน (คั่นด้วย comma) — ถ้ามีค่าที่ไม่ใช่ตัวเลข โปรแกรมจะ **exit 2**
ทันทีโดยไม่ทำงานทั้งในโหมดปกติและโหมดนำร่อง (กันเข้าใจผิดว่าไฟล์ถูกส่งแล้วทั้งที่ไม่มีใครตรงเงื่อนไข)

### 15.6 สลิปเงินเดือน (งาน 072)

poller ตัวเดิมอ่านเมลสลิปจากผู้ส่งรายเดียวกัน (`Subject` ขึ้นต้น `Payslip for … as of dd/mm/yyyy`) แล้ว **แจ้งเตือน
อย่างเดียว** — ไม่มีตัวเลขเงินเดือน ไม่มีไฟล์ PDF ไม่มีรหัสผ่าน

| ค่า | ความหมาย |
|---|---|
| `PAYSLIP_NOTIFY_ENABLED` | สวิตช์ของระยะนี้ (default `false`) — แยกจาก `LEAVE_NOTIFY_ENABLED` โดยสิ้นเชิง |
| `PAYSLIP_PORTAL_URL` | ลิงก์ระบบ HR ที่พนักงานล็อกอินไปเปิดสลิปเอง — ว่าง = ข้อความเหลือบรรทัดเดียว |

**ตารางที่เก็บ (สร้างด้วย `create_all` เหมือนตารางอื่น)**

| ตาราง | เก็บอะไร |
|---|---|
| `payslip_mail_items` | `message_id` (UNIQUE) · `imap_uid` · `uidvalidity` · `mail_date` · `employee_id` · `pay_period` (จากชื่อไฟล์แนบ) · `attachment_size` · `parse_status` · `parse_note` · `created_at` |
| `payslip_notifications` | หนึ่งแถวต่อ (ผู้รับ, งวด) — `outcome` ใช้คำชุดเดียวกับงาน 070 + `skipped_same_period` · `attempts` · `delivered_at` |

**ไม‌่เก็บ**: งวดสลิปที่อ่านจาก `Subject` (ใช้ตรวจไขว้เท่านั้น), ชื่อพนักงาน, ชื่อไฟล์แนบ, เนื้อเมล, ไฟล์ PDF, ยอดเงิน
และรหัสผ่านทุกชนิด · เมลสลิปถูกอ่านแบบ **header + `BODYSTRUCTURE` เท่านั้น** (ไม่โหลดไฟล์แนบ ไม่โหลดเนื้อเมล)
→ ชื่อไฟล์แนบต้องมีรูป `Payslip-<yyyymmdd>-<digits>[(<n>)].<ext>` (`(<n>)` มีหรือไม่มีก็ได้ และถูกเมิน)

**กติกาการแจ้ง**: หนึ่งครั้งต่อคนต่องวด — สลิปซ้ำในงวดเดียวกันถูกบันทึกเป็น `skipped_same_period` (นับไว้ให้เห็นจำนวน)
ตัวที่ได้แจ้งคือใบที่ `mail_date` เก่าที่สุด (เท่ากันเลือก UID น้อย) · หน้าต่าง 48 ชม. (`LEAVE_NOTIFY_MAX_AGE_HOURS`)
กติกาการ retry และ `send_line_text_notification` ใช้ตัวเดียวกับใบลา · allowlist ของงาน 071 มีผลกับสลิปด้วย

ข้อความที่ส่ง: การ์ด Flex งวดวันที่แบบไทย (เช่น `งวดวันที่ 30 ก.ย. 2569`) พร้อมปุ่มไปยัง `PAYSLIP_PORTAL_URL`
— ดู §15.7 · **ข้อความล้วนสำรอง** (เมื่องาน 074 ส่งการ์ดไม่ผ่าน) คือ
`สลิปเงินเดือนงวดวันที่ {dd/mm/yyyy} ส่งถึงอีเมลของคุณแล้ว` + (ถ้ามีลิงก์) `ดูรายละเอียดได้ที่ระบบ HR: {link}`

**คำสั่งสำหรับทดลอง (ทำตามลำดับ)**

```powershell
# 1) ตั้งค่าก่อน: PAYSLIP_PORTAL_URL=<ลิงก์ระบบ HR ใน .env ของจริงเท่านั้น> + PAYSLIP_NOTIFY_ENABLED=true
#    (ตัวอย่าง)
python -m app.leave_mail_poller --dry-run                  # ดูจำนวนสลิปที่จะเห็น โดยไม่เขียน ไม่ส่ง
python -m app.leave_mail_poller --pilot-history 10 --dry-run  # ต้องมี LEAVE_NOTIFY_ONLY_EMPLOYEES
python -m app.leave_mail_poller --pilot-history 10            # เก็บ+แจ้งเฉพาะคนในลิสต์ การ์ดติดป้าย ทดสอบ
```

**PDPA**: งานนี้ไม่ขอ ไม่เก็บ ไม่อ่านยอดเงิน ไม่เก็บไฟล์ PDF และไม่เกี่ยวข้องกับรหัสผ่าน (รหัสเปิด PDF เป็นรหัสประชาชนของ
พนักงานเอง ระบบไม่เคยเห็น) — เก็บเพียง «มีสลิปงวดนี้ ส่งถึงอีเมลแล้ว» เทียบกับหลักการ minimisation ใน
`docs/03-phase0-risk-pdpa.md` §3.5.1 (ความยินยอม/จำกัดวัตถุประสงค์ของข้อมูลอ่อนไหว) · เอกสารฉบับนั้น
**ไม่กล่าวถึงข้อมูลเงินเดือน/สลิปเลย** จึงไม่ขัดแย้งกัน แต่เป็นช่องว่างที่ควรเติมในตารางเก็บรักษา §3.5.4

### 15.7 การ์ด Flex ต่อคนต่อรอบ — แยกใบตามความหมาย (งาน 074)

แทนที่ข้อความล้วนของงาน 070/072: ทุกรายการที่ค้างส่งในรอบเดียวถูกรวมเป็น **push เดียวต่อผู้รับ 1 คน** ที่บรรจุ
**ได้ถึง 5 การ์ด (ขีดจำกัดของ LINE)** โดยแยก **หนึ่งการ์ดต่อหนึ่งความหมาย** เรียงตามนี้ (ความหมายที่ไม่มี = ไม่ส่งใบนั้น
ปกติจะมีการ์ดใบเดียว)

| ใบ | หัวเรื่อง | สีหัวการ์ด | ปุ่ม |
|---|---|---|---|
| รออนุมัติ | `มีใบลารออนุมัติ N ใบ` (คำบรรยาย `กรุณาพิจารณาใน e-Leave`) | เหลืองน้ำตาล `#b45309` | `เปิด e-Leave เพื่อพิจารณา` |
| ผลการพิจารณา | `ผลการพิจารณาใบลาของคุณ` | เขียว `#15803d` ถ้าอนุมัติทั้งหมด · แดง `#dc2626` ถ้าไม่อนุมัติทั้งหมด · ดำเทา `#0f172a` ถ้าปนกัน | `ดูใน e-Leave` |
| ยกเลิก | `ใบลาที่ถูกยกเลิก` | เทา `#64748b` | `ดูใน e-Leave` |
| สลิปเงินเดือน | `สลิปเงินเดือน` (งวดเป็นคำบรรยาย) | น้ำเงิน `#1d4ed8` | `ดูสลิป` → `PAYSLIP_PORTAL_URL` |

- **แถวรายการ:** สามบรรทัดชัดเจน — บรรทัดหัวเรื่อง (ชื่อผู้ขอตัวหนา / ประเภทลาตัวหนา) · บรรทัดรายละเอียด
  (ประเภทลา หรือคำผลการพิจารณา) · บรรทัดวันที่กับจำนวน (วันที่ชิดซ้าย จำนวนชิดขวา) · ชื่อและประเภทที่ยาวจะ
  **ขึ้นบรรทัดใหม่ไม่เกิน 2 บรรทัด** แล้วตัดด้วย `…` ส่วนวันที่และจำนวน **ไม่ตัดบรรทัด** · ในแต่ละใบมี **ตัวคั่น**
  ระหว่างแถวและระยะห่างที่อ่านสบายสำหรับภาษาไทย · **ไม่มีการต่อข้อความยาวด้วย `·` อีกแล้ว**
- **สีและตัวอักษร:** ทุกคู่สีผ่าน WCAG 4.5:1 (ต่ำสุดคือเทา `#64748b` บนตัวอักษรขาว = 4.76:1 · รายละเอียดแถว
  `#475569` บนพื้นขาว = 7.58:1 · ป้าย `ทดสอบ` `#334155` บน `#e2e8f0` = 8.40:1) · หัวการ์ด 20px ตัวหนา,
  หัวแถว 16px, รายละเอียด 14px, ระยะบรรทัด 12px, padding 16px
- **ปุ่ม:** ใช้ `link_url` ของรายการแรกที่มีในใบนั้น (ต้องขึ้นต้น `http`/`https` เท่านั้น ไม่งั้นไม่แสดงปุ่ม) ·
  **ลิงก์ที่เก็บไว้เป็นหน้าเข้าระบบ e-Leave แบบกลาง ๆ ไม่ใช่ deep link ต่อเอกสาร** (เมลทุกฉบับไม่มี token ประจำใบ)
  ดังนั้นปุ่มของทุกใบจะเปิดหน้า login เดียวกัน แล้วให้ผู้ใช้ไปดูรายการของตัวเองในระบบ
- **เพดาน 10 แถวต่อใบ:** เกินกว่านั้นแสดง 10 แถวแรก (เก่าสุดก่อน) แล้วปิดท้าย `และอีก N ใบ` · แถวส่วนเกินถูกบันทึก
  `delivered` + `outcome_detail = grouped_overflow`
- **เกิน 5 การ์ดในรอบเดียว:** การ์ดที่เกินไม่ถูกส่ง — แถวของมันถูกบันทึก `failed` + `outcome_detail = message_limit`
  เพื่อให้รอบถัดไปส่งใหม่ (ไม่มีการทิ้งเงียบ ๆ)
- **ถ้า LINE ปฏิเสธการ์ด (HTTP 400):** ระบบส่ง **ข้อความล้วนแบบเดิมของทุกรายการที่ค้าง** ในครั้งเดียว แล้วบันทึก
  `outcome_detail = flex_fallback_text` (ค่านี้ไม่ถูกทับด้วย `pilot_history`)

```bash
# ให้ผู้ใช้เป็นคนรัน (ส่งจริงเขามือถือ ไม่เขียนฐานข้อมูล ไม่แตะกล่องเมล)
python -m app.leave_mail_poller --send-test-card <employee_id>
```

`--send-test-card <employee_id>` ส่ง **การ์ดตัวอย่างจากข้อมูลสมมติ 4 ใบ** (รออนุมัติ 3 แถว หลายประเภทลา,
ผลการพิจารณา 1 อนุมัติ + 1 ไม่อนุมัติ, ยกเลิก 1 แถว, สลิป 1 ใบ) พร้อมป้าย `ทดสอบ` และ
**พิมพ์หนึ่งบรรทัดต่อการ์ด** เพื่อให้รู้เสมอว่าทำไมการ์ดใดไม่มา เช่น

```
leave-awaiting delivered
leave-results delivered
leave-cancelled delivered
payslip skipped (PAYSLIP_NOTIFY_ENABLED is off)
```

ปุ่มของตัวอย่างใช้ `link_url` ล่าสุดที่เก็บไว้ (อ่านด้วย `SELECT` ครั้งเดียว — ไม่บันทึก ไม่พิมพ์ค่าลิงก์ออกมา)
ถ้าไม่มีเลยจะใช้ `https://example.com/` · **เขียนฐานข้อมูล 0 แถว** · **exit 2** เฉพาะกรณีที่สวิตช์
`LEAVE_NOTIFY_ENABLED`/`PAYSLIP_NOTIFY_ENABLED` ปิดทั้งคู่ · ถ้าพนักงานยังไม่ผูก LINE จะพิมพ์
`skipped (no APPROVED LINE binding)` ให้ทุกใบแล้วจบด้วย **exit 0**

### 15.8 หน้าผู้อนุมัติใน LIFF — "ใบลาที่ต้องพิจารณา" (งาน 076)

หน้าสำหรับ **หัวหน้างาน/ผู้อนุมัติ** เปิดจากกระเป๋าบริการ (`/liff/portal` การ์ด "ใบลาที่ต้องพิจารณา") หรือเปิดตรงด้วย
`https://liff.line.me/<LIFF_ID>/approvals` (`<LIFF_ID>` คือค่า `line_liff_id` ในหน้าตั้งค่า ไม่ต้องฝังค่าจริงในเอกสารนี้)

- **เห็นอะไร:** เฉพาะ **ใบที่ผู้เรียกเป็นผู้อนุมัติ** เท่านั้น — ระบบไม่รับรหัสพนักงานจากฝั่งหน้าเว็บเลย ตัวตนมาจาก
  LINE ID token ที่ตรวจฝั่งเซิร์ฟเวอร์ + การผูกบัญชีที่อนุมัติแล้ว (ถ้ายังไม่ผูก/รออนุมัติ/ถูกตัดสิทธิ์ จะได้ข้อความ
  ปฏิเสธแบบเดียวกับหน้าอื่น) · คนที่ไม่ได้เป็นผู้อนุมัติของใครจะเห็นสถานะว่าง "ยังไม่มีใบลาให้คุณพิจารณา" เป็นปกติ
  ไม่ใช่ข้อผิดพลาด · การ์ดทุกใบในกระเป๋าไม่มีระบบสิทธิ์ตามบทบาท (ข้อจำกัดที่รู้อยู่ของงาน 031)
- **ช่วงเวลาและจำนวน:** แสดงใบที่ **มีความเคลื่อนไหวล่าสุดภายใน 60 วัน** (`APPROVALS_WINDOW_DAYS`) ใบใหม่สุดก่อน
  ทีละ **20 ใบ** (`APPROVALS_PAGE_SIZE`) แล้วกด "โหลดเพิ่ม" · ตัวเลขบนชิป (ทั้งหมด / รออนุมัติ / อนุมัติแล้ว /
  ไม่อนุมัติ / ยกเลิก) นับจากช่วงเวลาเดียวกัน
- **สถานะ:** ตัดสินจาก **แถวใหม่สุดของเอกสารนั้น** — ใบขอ → รออนุมัติ · ผลการพิจารณา → อนุมัติ/ไม่อนุมัติ ·
  ยกเลิก → ยกเลิก (แถวที่อ่านไม่สำเร็จถูกข้าม) และใช้การแยกสีเขียว/แดงตัวเดียวกับการ์ด LINE
- **อ่านเท่านั้น:** ไม่มีปุ่มอนุมัติ/ไม่อนุมัติในหน้านี้ (การตัดสินใจทำใน e-Leave) ปุ่มเดียวคือ "เปิด e-Leave"
  ซึ่งเปิดลิงก์ที่เมลเก็บไว้ · ไม่เขียนฐานข้อมูล ไม่บันทึก audit ไม่ส่งข้อความ LINE และไม่แตะกล่องเมล
- **ข้อจำกัดที่ต้องรู้:** ถ้าเมล **ใบขอ** ของเอกสารนั้นไม่เคยเข้าระบบ (เมลเก่ากว่าตัวอ่านเมล) เอกสารจะมองไม่เห็น
  โดยใครเลย เพราะตัวตนผู้อนุมัติอ่านจากแถวใบขอ — ระบบไม่เดาผู้อนุมัติเอง
- **ผู้ใช้ที่ถือว่าใช้งานได้:** ค่าพารามิเตอร์นำร่อง `LEAVE_NOTIFY_ONLY_EMPLOYEES` ไม่มีผลกับหน้านี้
  (หน้าอ่านจากข้อมูลที่เก็บไว้แล้วเท่านั้น)

### 15.9 เขตข้อมูลสำหรับรายงานการลา และการเติมย้อนหลัง (งาน 078)

ตาราง `leave_mail_items` มีคอลัมน์สำหรับรายงานเพิ่มอีกสามคอลัมน์ — เดิมเก็บไว้แต่ข้อความตามที่เมลส่งมา:

- `leave_type_code` เก็บ **รหัสประเภทการลาจาก `-NN` ที่นำหน้าข้อความประเภท** (เช่น `-05ป่วยมีใบแพทย์(ตามสิทธิ)-`
  ได้รหัส `05`) เก็บเป็นข้อความ รหัสนำหน้า `0` จึงไม่หาย ถ้าไม่มี `-NN` จะเป็น `NULL` — **รหัสมาจากข้อความเสมอ
  ไม่มีรายการประเภทคงที่ในโค้ด** ประเภทที่ 9 หรือใหม่กว่าจึงทำงานได้เอง
- `qty_value` เก็บ **จำนวนเชิงตัวเลข** และ `qty_unit` เก็บ **หน่วยตามที่เมลส่งมา** (เช่น `1.00` + `วัน`)
  · จำนวนที่เป็นชั่วโมง (`ชม.`) หรือหน่วยอื่นก็ถูกเก็บตามจริง
- (งาน 083) `qty_days` และ `qty_hours` เก็บ **ตัวเลขของหน่วยวันและหน่วยชั่วโมงแยกกัน** — ข้อความจริงของ Bplus
  ส่งจำนวนเดียวกันสองครั้ง (หน่วยไทย + คำแปลอังกฤษ เช่น `4.00 ชม. 4.00 Hr.`) จึงอ่านจาก **หน่วยไทยเท่านั้น**
  และ **ไม่แปลงชั่วโมงเป็นวัน** · คำสั่งเดิม `python -m app.leave_mail_poller --backfill-report-fields`
  เติมคอลัมน์ใหม่ให้แถวเก่าด้วย (เขียนเฉพาะคอลัมน์ที่เป็น `NULL`)

ค่าที่แปลงไม่ได้จะปล่อยเป็น `NULL` ใบลานั้นยังถูกบันทึกตามปกติ และ `parse_status` ไม่เปลี่ยน · สรุปผลการรัน
มีตัวนับ `unparsed_fields` เป็น **จำนวนเท่านั้น** ไม่มีค่า

คอลัมน์ทั้งสามถูกสร้างให้อัตโนมัติตอนสตาร์ท (`create_all` + `ADD COLUMN IF NOT EXISTS` แบบซ้ำได้ ไม่ลบข้อมูลเดิม)
สำหรับแถวเก่าที่มีอยู่ก่อนหน้า ให้เติมย้อนหลังด้วยคำสั่งเดียวกับที่ผู้ดูแลสั่งรันซ้ำได้:

```
python -m app.leave_mail_poller --backfill-report-fields
```

คำสั่งนี้แตะเฉพาะฐานข้อมูล ไม่ติดต่อกล่องเมล · **เขียนเฉพาะคอลัมน์ที่เป็น `NULL` เท่านั้น ไม่ทับค่าที่มีอยู่** ·
พิมพ์จำนวน (เห็น / เติม / ยังว่าง) ออกมาเท่านั้น · รันซ้ำรอบที่สองจะได้ 0 แถว · ข้อความต้นฉบับ `leave_type_text`
และ `qty_text` ยังคงเป็นแหล่งความจริง และป้ายที่แสดงต่อผู้ใช้ยังอ่านจากข้อความนั้นเหมือนเดิม

### 15.10 รายงานการลาบนหน้าเว็บผู้ดูแล (งาน 079)

เมนู **"รายงานการลา"** (`/dashboard/leave-report`) แสดง **การใช้งานรายพนักงาน × ประเภทการลา** — เปิดให้
**เฉพาะบทบาท Admin** (เมนูถูกเพิ่มให้ Admin อัตโนมัติตอนสตาร์ทและให้สิทธิ์เฉพาะ Admin · Supervisor/User
จะถูกปฏิเสธเหมือนหน้าผู้ดูแลอื่น ๆ)

- **นับอะไร:** "ใบที่ใช้ไป" = **เอกสารที่อนุมัติแล้วเท่านั้น** (นับตามเอกสาร · ใบที่ถูกยกเลิกไม่นับ ·
  เอกสารที่ไม่มีเลขที่เอกสารถือเป็นหนึ่งเคส) · **จำนวนวัน** มาจากคอลัมน์ `qty_days` ของใบนั้น — ใบที่เป็น
  **ชั่วโมงอย่างเดียว** (`qty_hours` แต่ไม่มี `qty_days`) นับเป็นใบและรวมชั่วโมงไว้ในคอลัมน์
  **"ชม. (ไม่มีจำนวนวัน)"** · ใบที่ไม่มีทั้งสองตัวเลขอยู่ในคอลัมน์ **"ไม่ระบุจำนวน"** — **ไม่แปลงหน่วย**
  ไม่ตัดทิ้ง
- **ช่วงวันที่และขีดจำกัด:** กรองด้วย **วันที่ลาของใบลา** · ค่าเริ่มต้นคือปีปฏิทินปัจจุบัน (เขตเวลา
  Asia/Bangkok) · ช่วงกว้างสุด **3 ปี** (เกินกว่านั้นจะได้ข้อความไทยแจ้งให้แคบลง) · CSV ส่งออกได้ไม่เกิน
  **20 000 แถว** (เกินแล้วให้เลือกช่วงวันที่ให้แคบลง) · ลิงก์ "เปิด e-Leave" เปิดเฉพาะลิงก์ `http/https`
- **การแจ้งเตือน LINE:** การ์ดท้ายหน้าแสดงจำนวนผลการส่งต่อเหตุการณ์/ผลลัพธ์ และจำนวนผู้รับที่ยังไม่ถึง
  (ไม่มีรายชื่อในรอบนี้) · การอ่านไม่ถูกบันทึก audit · **การส่งออก CSV เขียน audit หนึ่งแถว** (ใคร กรองอะไร
  จำนวนกี่แถว ไม่มีเนื้อหา)
- **ยังไม่มีในรอบนี้:** การเทียบ **สิทธิ์ลาต่อปี** (โควตา/คงเหลือ) — รอบนี้แสดงเฉพาะ "ที่ใช้ไป"

### 15.11 เมลที่หัวข้ออ่านไม่ได้ — ตัวนับ `undecodable_header` (งาน 081)

- **ความหมายของตัวนับ:** สรุปผลการรันของตัวอ่านเมลมีบรรทัด `undecodable_header` = **จำนวนเมลที่หัวข้อ (Subject)
  หรือผู้ส่ง (From) เป็นข้อความ 8 บิตที่อ่านไม่ได้จริง** (ไม่ใช่ UTF-8 และไม่ใช่ windows-874/TIS-620) — เมลชนิดนี้
  **ไม่ถูกเก็บลงฐานข้อมูล** แต่ **ไม่ถูกทิ้งเงียบ ๆ อีกต่อไป** เพราะถูกนับไว้ให้เห็นในทุกรอบ · เมลที่หัวข้อเป็น
  windows-874 แบบไม่เข้ารหัส MIME (ซึ่ง Outlook/Exchange ส่งมา) อ่านได้ตามปกติแล้ว และนับเป็นใบลาตามเดิม
- **สิ่งที่ต้องทำ:** ให้ **แจ้งผู้พัฒนา** เมื่อตัวนับนี้มากกว่า 0 เพื่อตรวจเมลฉบับนั้นที่ต้นทาง · **ห้าม forward
  ต่อหรือแก้เมลนั้นเอง** · ตัวนับนี้ **ไม่เก็บและไม่พิมพ์ข้อความในหัวข้อเมล** (นับจำนวนเท่านั้น)


---

*Last updated: 2026-10-12 | FutureSign Corporate Template v1.x*
