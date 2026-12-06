# Hartley Coffee — aplicación web con base de datos relacional y acceso seguro

Aplicación de gestión para una cafetería (ventas, gastos, inventario y productos) con frontend HTML/CSS/JS, API en Python + Flask, ORM Flask-SQLAlchemy y PostgreSQL en Neon, desplegada en Render.

**Versión 2.0 (Semana 12):** agrega autenticación, autorización por roles, código de turno diario y bitácora de accesos.

## Arquitectura

- **Frontend:** HTML, CSS y JavaScript (`static/index.html`).
- **Backend:** Python + Flask (API REST) servido con Gunicorn.
- **ORM:** Flask-SQLAlchemy (consultas parametrizadas).
- **Base de datos:** PostgreSQL (Neon) en producción, SQLite en local.
- **Herramienta del administrador:** `herramientas/owve_acceso.py` (Python 3.4 o superior).

## Modelo relacional

| Tabla | Propósito |
|---|---|
| `products` | Catálogo de cafés, extras y combos |
| `combo_components` | Componentes de cada combo (FK a `products`) |
| `sales` | Ventas: precio histórico, cantidad y fecha (FK a `products`) |
| `expenses` | Gastos por categoría |
| `inventory` | Inventario y notas de la jornada |
| `extra_stock` | Stock inicial y final de cada extra (FK a `products`) |
| `users` | Usuarios, rol (`admin` / `cajero`), estado y hash de la contraseña |
| `access_log` | Bitácora de ingresos, fallos, bloqueos y salidas (FK a `users`) |

Las tablas nuevas se crean solas al iniciar (`db.create_all()`), sin tocar los datos existentes en Neon.

## Control de acceso

| Rol | Cómo entra | Qué puede hacer |
|---|---|---|
| **admin** | Usuario + contraseña (se guarda solo el hash PBKDF2-SHA256) | Todo: productos, gastos, eliminar registros, jornada nueva, respaldos, gestión de cajeros y bitácora |
| **cajero** | Usuario + **código de turno** de 16 caracteres que cambia cada día | Registrar ventas, cargar inventario y ver el resumen |

**Código de turno:** `HMAC-SHA256(DAILY_SECRET, "usuario|AAAA-MM-DD")`, codificado en 16 caracteres sin letras confusas (`XXXX-XXXX-XXXX-XXXX`). El servidor lo recalcula en cada ingreso con la fecha de Chile, así que vence solo a medianoche. No se guarda en la base de datos ni en el repositorio. La sesión del cajero también vence al cambiar el día.

Otras medidas implementadas:

- Los permisos se validan **en el servidor** (decoradores `login_required` y `role_required`, más una revisión de cambios para el rol cajero). Ocultar botones en la interfaz es solo comodidad.
- Sesión firmada con `SECRET_KEY` en una cookie `HttpOnly`, `Secure` y `SameSite=Strict`, con duración máxima de 12 horas.
- Bloqueo de 15 minutos después de 5 intentos fallidos por usuario (o 20 por IP), registrado en `access_log`.
- Mensaje de error genérico y tiempo de respuesta constante (no revela si el usuario existe).
- Protección CSRF: SameSite más la cabecera obligatoria `X-Requested-With` en toda escritura de la API.
- Cabeceras de seguridad: CSP, `X-Frame-Options`, `nosniff`, `Referrer-Policy` y HSTS.
- Validación de tipos, largos, referencias y fechas; tamaño máximo de solicitud de 2 MB; transacciones con `rollback`.
- Inyección SQL: todo pasa por el ORM, nunca se concatena SQL con datos del usuario.

## Configurar Render (una sola vez)

1. En tu equipo, ejecuta `python herramientas/owve_acceso.py`:
   - Opción **3**: genera `SECRET_KEY` y `DAILY_SECRET` (guarda `DAILY_SECRET` en `secreto_turno.txt`).
   - Opción **2**: escribe tu contraseña de administrador y copia el `ADMIN_PASSWORD_HASH`.
2. En Render > tu servicio > **Environment**, agrega:
   - `SECRET_KEY`
   - `DAILY_SECRET`
   - `ADMIN_USERNAME` (por ejemplo `admin`)
   - `ADMIN_PASSWORD_HASH`
   - `DATABASE_URL` (ya existe, la de Neon)
3. Guarda los cambios y despliega (*Save, rebuild and deploy*).
4. Entra como admin, ve a **Resumen > Equipo y accesos** y crea los cajeros.
5. Cada día, opción **1** del script: muestra el código de turno de cada cajero.

> En producción la app **no arranca** si falta `SECRET_KEY` o `DAILY_SECRET`. Esto es intencional: evita quedar en línea con secretos débiles.

## Ejecutar localmente

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
export SECRET_KEY=... DAILY_SECRET=... ADMIN_PASSWORD_HASH='pbkdf2:sha256:600000$...'
python app.py
```

Abrir http://127.0.0.1:5000

## API

| Método y ruta | Acceso | Uso |
|---|---|---|
| `GET /health` | público | Estado del servidor y la base de datos |
| `POST /api/login` · `POST /api/logout` · `GET /api/me` | público / sesión | Autenticación |
| `GET /api/state` · `PUT /api/state` | sesión (permisos según rol) | Leer y guardar el estado de la cafetería |
| `GET/POST /api/users` · `PATCH/DELETE /api/users/<id>` | admin | CRUD de cajeros |
| `GET /api/access-log` | admin | Últimos 30 accesos |
| `GET /api/schema` | admin | Tablas y motor de base de datos |

## Historial de versiones

- **1.0 (Semana 10):** migración de `localStorage` a Flask + PostgreSQL (Neon) en Render, con CRUD completo.
- **2.0 (Semana 12):** autenticación, roles, código de turno diario, bloqueo por intentos, bitácora, CSRF y cabeceras de seguridad.
