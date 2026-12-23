![Mi reloj guarda los datos. Esto decide qué hacer con ellos.](docs/portada.png)

# El cerebro de mi app de entrenamiento

Entreno gym y corro. Antes se me olvidaban los pesos, cargaba lo mismo estando agotado y no sabía cuándo subir. Este backend lee mi reloj Garmin cada mañana, arma el entreno del día y lo manda de vuelta al reloj.

**[Ver la app con mis datos reales](https://training-front-drab.vercel.app)** (solo lectura) · [La parte visual: frontend](https://github.com/esteban0903/trainingFront)

## Qué mira antes de decidir

![Sueño, energía, corazón, estrés, trotes, gym y dolores](docs/senales.png)

## Cómo decide

| Si pasa esto | Hace esto |
|---|---|
| Completé las repeticiones con el peso actual | Sube el peso o las repeticiones |
| Llego con varias señales de cansancio | Baja la exigencia del día |
| Un trote me salió muy duro o lo corté antes | Lo cuenta como cansancio para los días siguientes |
| Me duele algo | Quita o cambia los ejercicios que lo cargan |
| Estoy enfermo | Ese día es descanso y el resto de la semana se reacomoda |
| Me salté una sesión | La pasa a otro día que sirva |

Y hay reglas que no se rompen: los días de trote no hay gym, y los días de pierna no hay brazo.

## Un día normal

```mermaid
flowchart LR
    A[Reloj Garmin] -->|cada mañana| B[Lee sueño, energía<br/>y entrenos]
    B --> C[Compara con<br/>lo que es normal en mí]
    C --> D[Decide sesión,<br/>pesos y km]
    D --> E[App: me explica<br/>el porqué]
    D -->|entreno listo| A
```

## Por dentro

Python, FastAPI y SQLAlchemy, con PostgreSQL en Neon, desplegado en Vercel. Cada caso real que rompió el plan terminó convertido en una prueba automática: ya son más de 260.

**Seguridad:** cualquiera puede mirar, pero toda acción que cambia datos o habla con Garmin exige la clave del dueño (`ADMIN_TOKEN`). Las claves viven en variables de entorno, nunca en el código.

<details>
<summary><b>Correrlo en tu computador</b></summary>

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # y pon tus datos
python -m uvicorn backend.main:app --port 8000
```

| Variable | Para qué sirve |
|---|---|
| `DATABASE_URL` | Base de datos PostgreSQL. Si la quitas, usa un archivo SQLite local |
| `GARMIN_EMAIL`, `GARMIN_PASSWORD` | Tu cuenta de Garmin Connect |
| `MOCK_GARMIN` | `true` para probar con datos inventados, sin cuenta de Garmin |
| `DEFAULT_START_DATE` | Desde qué fecha traer entrenos |
| `ADMIN_TOKEN` | Clave del dueño. **Sin ella, cualquiera puede modificar los datos** |
| `CRON_SECRET` | Protege la sincronización automática de la mañana |
| `APP_TZ` | Tu zona horaria, por ejemplo `America/Bogota` |

La lista de rutas de la API queda en http://localhost:8000/docs.

</details>

<details>
<summary><b>Correr las pruebas</b></summary>

```bash
python -m pytest backend/tests
```

</details>

---

Proyecto personal e independiente, sin relación con Garmin. No reemplaza a un entrenador ni a un médico.
